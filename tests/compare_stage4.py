#!/usr/bin/env python3
"""Replay isolated SQLite stage-4 RPC cases on C and Go."""

import argparse
from contextlib import closing, ExitStack
import json
from pathlib import Path
import socket
import sqlite3
from tempfile import TemporaryDirectory
import time

from compare_permissions import DATABASES, call_raw, load_scenarios, prepare, read_json, sha256
from compare_read_rpc import normalized_response, typed_response
from compare_share_writes import BASELINE_COMMIT, check, server, substitute


SENSITIVE_FIELDS = {"password", "passwd", "password-hash", "pwd-hash", "key", "iv", "token"}


def normalize(value, aliases, time_fields, earliest, latest):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in time_fields:
                unit, marker = time_fields[key]
                if type(item) is not int or not earliest <= item // unit <= latest:
                    raise ValueError(f"{key} 不在回放时间范围内")
                result[key] = marker
            elif key.replace("_", "-") in SENSITIVE_FIELDS and isinstance(item, str) and item not in aliases:
                result[key] = {"length": len(item)}
            else:
                result[key] = normalize(item, aliases, time_fields, earliest, latest)
        return result
    if isinstance(value, list):
        return [normalize(item, aliases, time_fields, earliest, latest) for item in value]
    if isinstance(value, str):
        return aliases.get(value, value)
    return value


def inspect_database(root, queries):
    results = {}
    for name, query in queries.items():
        database = root / DATABASES[query.get("database", "seafile.db")]
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            rows = connection.execute(query["sql"], query.get("params", []))
            results[name] = [list(row) for row in rows]
    return results


def seed_databases(root, statements):
    with ExitStack() as transactions:
        connections = {}
        for statement in statements:
            database = root / DATABASES[statement.get("database", "seafile.db")]
            if database not in connections:
                connection = transactions.enter_context(closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)))
                transactions.enter_context(connection)
                connections[database] = connection
            connections[database].execute(statement["sql"], statement.get("params", []))


def replay(client, root, steps, symbols, aliases, earliest):
    if not steps:
        raise ValueError("场景没有声明 RPC 步骤")
    for item in steps:
        step = substitute(item, symbols)
        method, *params = step["request"]
        typed = None
        if step.get("raw_only"):
            raw = call_raw(client, step["request"])
        else:
            client.response = None
            typed = typed_response(client, step.get("python_method", method), params)
            raw = client.response
            if raw is None:
                raise ValueError(f"{step['name']} 没有原始响应")
            typed = json.loads(normalized_response(typed))
        if alias := step.get("capture"):
            value = raw.get("ret")
            if not isinstance(value, str) or not value or alias in symbols or value in aliases:
                raise ValueError(f"{step['name']} 返回值无法作为唯一符号记录")
            symbols[alias] = value
            aliases[value] = "$" + alias
        observed = {"name": step["name"], "raw": raw, "python": typed}
        if queries := step.get("inspect"):
            observed["sqlite"] = inspect_database(root, queries)
        time_fields = {name: (1, "<unix-seconds>") for name in step.get("time_fields", [])}
        time_fields.update({name: (1_000_000, "<unix-microseconds>")
                            for name in step.get("microsecond_fields", [])})
        yield normalize(observed, aliases, time_fields, earliest, int(time.time()))


def observe(binary, c_binary, root, profile, *, go):
    if config := profile.get("config_append"):
        with (root / "seafile.conf").open("a", encoding="utf-8") as settings:
            settings.write("\n" + config + "\n")
    symbols = profile.get("symbols", {}).copy()
    seed_databases(root, substitute(profile.get("seed", []), symbols))
    aliases = {}
    earliest = int(time.time())
    output = {}
    for phase in ("steps", "after_restart", "after_c_handoff"):
        if phase not in profile:
            continue
        use_go = go and phase != "after_c_handoff"
        start = c_binary if phase == "after_c_handoff" else binary
        management = use_go and profile.get("management", False)
        writes = use_go and profile.get("share_writes", False)
        extra_args = ("--enable-management-rpcs",) if management else ()
        with server(start, root, writes=writes, extra_args=extra_args) as (client, _):
            output[phase] = list(replay(client, root, profile[phase], symbols, aliases, earliest))
    return output


def expected_for_go(baseline, profile):
    expected = {}
    differences = 0
    symbols = profile.get("symbols", {})
    for phase, responses in baseline.items():
        expected[phase] = []
        for step, response in zip(profile[phase], responses, strict=True):
            if "go_expected" not in step:
                expected[phase].append(response)
                continue
            override = substitute(step["go_expected"], symbols)
            if phase == "after_c_handoff" or not override or override.keys() - {"raw", "python", "sqlite"}:
                raise ValueError(f"{step['name']} 的 go_expected 字段无效")
            expected[phase].append(response | override)
            differences += 1
    return expected, differences


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("suite")
    parser.add_argument("baseline", type=Path)
    parser.add_argument("target_impl", choices=("c", "go"))
    parser.add_argument("target", type=Path, nargs="?")
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    try:
        socket.setdefaulttimeout(8)
        if args.record and args.suite == "all":
            parser.error("记录冻结响应时指定单个场景组")
        if args.target_impl == "go" and (args.target is None or args.record):
            parser.error("C 对 Go 需要待测 Go 二进制，冻结响应必须用 C 生成")
        baseline = args.baseline.resolve(strict=True)
        target_go = args.target_impl == "go"
        target = args.target.resolve(strict=True) if target_go else baseline
        fixtures = args.fixtures.resolve()
        manifest = read_json(fixtures / "manifest.json")
        v2 = fixtures.parent / "v2"
        if manifest["fixture"] != "v5" or manifest["c_commit"] != BASELINE_COMMIT:
            raise ValueError("v5 基线版本不匹配")
        if sha256(v2 / "manifest.json") != manifest["v2_manifest_sha256"]:
            raise ValueError("v2 清单 SHA-256 不匹配")
        paths = [fixtures / f"{args.suite}.json"]
        if args.suite == "all":
            paths = [p for p in sorted(fixtures.glob("*.json"))
                     if p.name != "manifest.json" and not p.name.endswith(".expected.json")]
        if not paths:
            raise ValueError("没有可运行的场景组")
        for path in paths:
            profiles = read_json(path)["profiles"]
            if not profiles:
                raise ValueError(f"{path.stem} 没有可运行的场景")
            expected = {} if args.record else read_json(path.with_suffix(".expected.json"))
            if not args.record and profiles.keys() != expected.keys():
                raise ValueError(f"{path.stem} 的配置组与冻结响应不一致")
            recorded = {}
            for name, profile in profiles.items():
                if not profile.get("steps"):
                    raise ValueError(f"{path.stem}/{name} 没有步骤")
                scenario, _ = load_scenarios(v2, profile["snapshot"])
                with TemporaryDirectory(prefix="sf-v5-", dir="/tmp") as directory:
                    root = Path(directory)
                    for role in ("baseline", "target"):
                        prepare(v2, scenario, root / role)
                    old = observe(baseline, baseline, root / "baseline", profile, go=False)
                    compare_go = target_go and not profile.get("c_only", False)
                    new = observe(target if compare_go else baseline, baseline, root / "target", profile, go=compare_go)
                    if not args.record:
                        check(f"{name} 冻结响应与 C", expected[name], old)
                    expected_target, differences = expected_for_go(old, profile) if compare_go else (old, 0)
                    check(f"{name} 待测实例与预期", expected_target, new)
                    count = sum(map(len, new.values()))
                    implementation = "C/Go" if compare_go else "C/C"
                    result = f"通过，其中 {differences} 个步骤按 Go 单独校验" if differences else "零差异"
                    print(f"{path.stem}/{name}：{implementation} {count} 个步骤{result}")
                    recorded[name] = old
            if args.record:
                with args.record.open("x", encoding="utf-8") as output:
                    json.dump(recorded, output, ensure_ascii=False, indent=2)
                    output.write("\n")
        return 0
    except (KeyError, OSError, ValueError, sqlite3.Error) as err:
        parser.exit(1, f"v5 对拍失败：{err}\n")


if __name__ == "__main__":
    raise SystemExit(main())
