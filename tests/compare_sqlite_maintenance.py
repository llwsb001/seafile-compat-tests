#!/usr/bin/env python3
"""Replay offline SQLite maintenance against independently prepared v8 copies."""

import argparse
from configparser import ConfigParser, Error as ConfigError
from contextlib import closing
from difflib import unified_diff
from hashlib import sha256 as digest
from itertools import islice
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tarfile
from tempfile import TemporaryDirectory

from compare_permissions import DATABASES, read_json, sha256
from sqlite_v8 import load_fixtures, prepare_copy, record_expected, relative_path, suite_paths


FLAGS = {
    "fsck": {"-f", "--force", "-s", "--shallow", "-S", "--check-file-size", "-r", "--repair"},
    "gc": {"-C", "--check", "-D", "--dry-run", "-r", "--rm-deleted", "-R", "--rm-fs", "-V", "--verbose"},
}
OPTIONS = {
    "fsck": {"-t", "--threads", "-i", "--id-prefix", "-E", "--export"},
    "gc": {"-t", "--thread-num", "-i", "--id-prefix"},
}
IDENTIFIER = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_-]*")


def check(label: str, expected, actual) -> None:
    if expected != actual:
        frozen = json.dumps(expected, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
        observed = json.dumps(actual, ensure_ascii=False, indent=2, sort_keys=True).splitlines()
        differences = unified_diff(frozen, observed, fromfile="预期", tofile="实际", n=1, lineterm="")
        raise ValueError(f"{label}\n" + "\n".join(islice(differences, 28)))


def sqlite_json(value: bytes) -> dict:
    return {"blob": value.hex()}


def database_state(path: Path) -> dict:
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        schema = dict(db.execute("SELECT name, sql FROM sqlite_schema WHERE type = 'table' ORDER BY name"))
        tables = {}
        for name, sql in schema.items():
            quoted = name.replace('"', '""')
            rows = sorted(json.dumps(row, ensure_ascii=False, default=sqlite_json)
                          for row in db.execute(f'SELECT * FROM "{quoted}"'))
            checksum = digest(json.dumps([sql, rows], ensure_ascii=False).encode()).hexdigest()
            tables[name] = {"rows": len(rows), "sha256": checksum}
        return tables


def state(root: Path) -> dict:
    storage = root / "data/storage"
    objects = {path.relative_to(storage).as_posix(): sha256(path)
               for path in sorted(storage.rglob("*")) if path.is_file()}
    tables = {f"{database}/{table}": value
              for database, location in DATABASES.items()
              for table, value in database_state(root / location).items()}
    return {"objects": objects, "sqlite": tables}


def state_changes(before: dict, after: dict) -> dict:
    result = {}
    for group, left in before.items():
        right = after[group]
        result[group] = {
            name: {"before": left.get(name), "after": right.get(name)}
            for name in sorted(left.keys() | right.keys()) if left.get(name) != right.get(name)
        }
    return result


def tree_entry(path: Path) -> dict:
    if path.is_symlink():
        return {"kind": "symlink", "target": str(path.readlink())}
    if path.is_dir():
        return {"kind": "directory"}
    if path.is_file():
        return {"kind": "file", "size": path.stat().st_size, "sha256": sha256(path)}
    raise ValueError(f"导出场景存在不支持的文件类型：{path}")


def file_tree(root: Path, exclude: Path | None = None) -> dict:
    if not root.exists():
        return {}
    files = {".": tree_entry(root)}
    if root.is_dir():
        for path in sorted(root.rglob("*")):
            if exclude is None or not path.is_relative_to(exclude):
                files[path.relative_to(root).as_posix()] = tree_entry(path)
    return files


def setup(root: Path, profile: dict) -> None:
    config = ConfigParser(interpolation=None)
    with (root / "seafile.conf").open(encoding="utf-8") as settings:
        config.read_file(settings)
    if config.get("database", "type").lower() != "sqlite":
        raise ValueError("维护场景需要 SQLite 配置")
    (root / "data/tmpfiles").mkdir(exist_ok=True)
    storage = root / "data/storage"
    if names := profile.get("remove"):
        removed = root / "removed-objects"
        removed.mkdir()
        for index, name in enumerate(names):
            path = relative_path(root, name)
            if not path.is_relative_to(storage) or not path.is_file():
                raise ValueError(f"只能移除样本副本中的对象文件：{name}")
            path.rename(removed / str(index))


def cli_arguments(root: Path, kind: str, step: dict) -> list[str]:
    directories = {"central": root, "ccnet": root / "ccnet", "data": root / "data"}
    for key, name in step.get("config_dirs", {}).items():
        if key not in directories:
            raise ValueError(f"未知的配置目录：{key}")
        directories[key] = relative_path(root, name)
    args = ["-F", str(directories["central"]), "-c", str(directories["ccnet"]), "-d", str(directories["data"])]
    pending = iter(step["args"])
    for item in pending:
        if item in FLAGS[kind] or item in ("-h", "--help", "--unknown-option") or IDENTIFIER.fullmatch(item):
            args.append(item)
            continue
        if item not in OPTIONS[kind]:
            raise ValueError(f"{kind} 参数无效：{item}")
        value = next(pending, "")
        if item in ("-E", "--export"):
            value = str(relative_path(root, value))
        elif not IDENTIFIER.fullmatch(value):
            raise ValueError(f"{kind} 参数 {item} 缺少有效值")
        args.extend((item, value))
    return args


def read_output(label: str, result: subprocess.CompletedProcess, rules: dict) -> dict:
    if not rules:
        raise ValueError(f"{label} 必须检查有意义的输出")
    observed = {}
    for name, rule in rules.items():
        streams = rule.keys() & {"stdout", "stderr"}
        if len(streams) != 1 or rule.keys() - {"stdout", "stderr", "absent", "count"}:
            raise ValueError(f"{label} 的输出规则无效：{name}")
        stream = next(iter(streams))
        content = getattr(result, stream)
        regex = re.compile(rule[stream], re.MULTILINE)
        if regex.groups > 1 or not rule[stream]:
            raise ValueError(f"{label} 的输出规则最多声明一个捕获组：{name}")
        matches = [match.group(regex.groups) for match in regex.finditer(content)]
        if any(not match for match in matches):
            raise ValueError(f"{label} 的输出规则匹配了空值：{name}")
        if "count" in rule:
            valid = type(rule["count"]) is int and len(matches) == rule["count"] and "absent" not in rule
        else:
            valid = bool(matches) != rule.get("absent", False)
        if not valid:
            raise ValueError(f"{label} 的 {stream} 不符合输出规则 {name}：\n{content[-4000:]}")
        observed[name] = sorted(matches)
    return observed


def observe(root: Path, profile: dict, binaries: dict, *, go: bool) -> dict:
    setup(root, profile)
    initial = state(root)
    if not initial["objects"]:
        raise ValueError("维护样本没有对象")
    before = initial
    steps = []
    env = {key: os.environ[key] for key in ("PATH", "LD_LIBRARY_PATH") if key in os.environ}
    for step in profile["steps"]:
        kind = step["cli"]
        binary = binaries.get(kind)
        if binary is None:
            raise ValueError(f"需要提供{' Go' if go else ' C'} 的 {kind} 二进制")
        label = step["name"]
        args = cli_arguments(root, kind, step)
        export_path = None
        if name := step.get("export_output"):
            export_path = relative_path(root, name)
            output_dirs = [args[i + 1] for i, flag in enumerate(args) if flag in ("-E", "--export")]
            if kind != "fsck" or output_dirs != [str(export_path)]:
                raise ValueError(f"{label} 的 export_output 必须与 -E 指定的路径一致")
            before_files = file_tree(root, export_path)
        cwd = relative_path(root, step["cwd"]) if "cwd" in step else root
        result = subprocess.run([str(binary), *args], cwd=cwd, capture_output=True, text=True,
                                encoding="utf-8", timeout=45, env=env | {"TZ": "UTC", "LC_ALL": "C"})
        code = step.get("go_exit_code", step["exit_code"]) if go else step["exit_code"]
        if type(code) is not int or code < 0 or result.returncode != code:
            raise ValueError(f"{label} 返回 {result.returncode}，预期 {code}\n"
                             f"stdout:\n{result.stdout[-4000:]}\nstderr:\n{result.stderr[-4000:]}")
        rules = step.get("go_output", step["output"]) if go else step["output"]
        output = read_output(label, result, rules)
        if go and "go_assert_output" in step:
            read_output(label, result, step["go_assert_output"])
        after = state(root)
        observed = {"name": label, "exit_code": result.returncode, "output": output,
                    "state": state_changes(before, after)}
        if export_path is not None:
            check(f"{label} 导出目录外的文件", before_files, file_tree(root, export_path))
            observed["export"] = file_tree(export_path)
        steps.append(observed)
        before = after
    return {"initial": initial, "steps": steps}


def expected_for_go(baseline: dict, profile: dict) -> dict:
    steps = []
    for observed, step in zip(baseline["steps"], profile["steps"], strict=True):
        values = {key: step[f"go_{key}"] for key in ("exit_code", "state") if f"go_{key}" in step}
        steps.append(observed | values)
    return baseline | {"steps": steps}


def compare_suite(path: Path, fixtures: Path, v2: Path, args) -> None:
    profiles = read_json(path)["profiles"]
    if not profiles:
        raise ValueError(f"{path.stem} 没有可运行的场景")
    frozen = {} if args.record else read_json(path.with_suffix(".expected.json"))
    if not args.record:
        check(f"{path.stem} 冻结场景", sorted(profiles), sorted(frozen))

    recorded = {}
    for name, profile in profiles.items():
        label = f"{path.stem}/{name}"
        names = [step["name"] for step in profile["steps"]]
        if not names or len(set(names)) != len(names):
            raise ValueError(f"{label} 没有步骤或存在重名步骤")
        use_go = args.impl == "go" and not profile.get("c_only", False)
        with TemporaryDirectory(prefix="sf-v8-cli-") as directory:
            roots = [Path(directory).resolve() / role for role in ("baseline", "target")]
            for root in roots:
                prepare_copy(fixtures, v2, root, profile)
            old = observe(roots[0], profile, args.c_binaries, go=False)
            if not args.record:
                check(f"{label} 冻结响应与 C", frozen[name], old)
            new = observe(roots[1], profile, args.go_binaries if use_go else args.c_binaries, go=use_go)
            expected = expected_for_go(old, profile) if use_go else old
            check(f"{label} C 与待测实例", expected, new)
        recorded[name] = old
        print(f"{label}：C/{'Go' if use_go else 'C'} 通过 {len(new['steps'])} 个离线命令")
    if args.record:
        record_expected(args.record, recorded)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("suite")
    parser.add_argument("impl", choices=("c", "go"))
    for role in ("c", "go"):
        for name in FLAGS:
            parser.add_argument(f"--{role}-{name}", type=Path)
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    if args.record and (args.impl != "c" or args.suite == "all"):
        parser.error("记录冻结响应时需要单个 C 场景组")
    if args.impl == "c" and (args.go_fsck or args.go_gc):
        parser.error("C 对 C 使用同一组锁定的 C 二进制")
    try:
        for role in ("c", "go"):
            paths = {name: getattr(args, f"{role}_{name}") for name in FLAGS}
            setattr(args, f"{role}_binaries", {name: path.resolve(strict=True)
                                               for name, path in paths.items() if path})
        fixtures = args.fixtures.resolve()
        v2 = load_fixtures(fixtures)
        for path in suite_paths(fixtures / "maintenance", args.suite):
            compare_suite(path, fixtures, v2, args)
        return 0
    except (KeyError, OSError, ValueError, sqlite3.Error, ConfigError, tarfile.TarError,
            re.error, subprocess.TimeoutExpired) as error:
        parser.exit(1, f"v8 离线维护对拍失败：{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
