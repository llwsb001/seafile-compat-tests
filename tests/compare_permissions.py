#!/usr/bin/env python3
"""Prepare frozen SQLite v2 copies and compare Searpc permissions."""

import argparse
import hashlib
import json
from pathlib import Path
import shutil
import tarfile

DATABASES = {
    "seafile.db": "data/seafile.db",
    "config.db": "ccnet/misc/config.db",
    "usermgr.db": "ccnet/PeerMgr/usermgr.db",
    "groupmgr.db": "ccnet/GroupMgr/groupmgr.db",
    "orgmgr.db": "ccnet/OrgMgr/orgmgr.db",
}


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def read_json(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def load_scenarios(fixtures: Path, scenario_set: str):
    manifest = read_json(fixtures / "manifest.json")
    if manifest["fixture"] != "v2" or not manifest["c_commit"]:
        raise ValueError("需要带 C 基线版本的 v2 清单")
    scenario = manifest["scenario_sets"][scenario_set]
    snapshot = scenario["snapshot"]
    files = {
        "storage.tar.gz", scenario["config"], scenario["cases"],
        *(f"db/{snapshot}/{name}" for name in DATABASES),
    }
    for name in sorted(files):
        if sha256(fixtures / name) != manifest["sha256"][name]:
            raise ValueError(f"样本 SHA-256 不匹配：{name}")
    cases = read_json(fixtures / scenario["cases"])
    names = [case["name"] for case in cases]
    if not names or len(set(names)) != len(names):
        raise ValueError(f"场景集为空或名称重复：{scenario_set}")
    return scenario, cases


def prepare(fixtures: Path, scenario: dict, out: Path):
    out.mkdir()
    for name, relative in DATABASES.items():
        destination = out / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(fixtures / "db" / scenario["snapshot"] / name, destination)
    shutil.copyfile(fixtures / scenario["config"], out / "seafile.conf")
    with tarfile.open(fixtures / "storage.tar.gz") as archive:
        archive.extractall(out / "data", filter="data")


def call_raw(client, request: list):
    return json.loads(client.call_remote_func_sync(json.dumps(request)))


def redact(value):
    if isinstance(value, dict):
        return {key: "<fixture password>" if key == "password" and isinstance(item, str)
                else redact(item) for key, item in value.items()}
    if isinstance(value, list):
        return [redact(item) for item in value]
    return value


def different_fields(left, right, path="$"):
    from compare_read_rpc import normalized_response

    if type(left) is type(right) and isinstance(left, dict):
        for key in sorted(left.keys() | right.keys()):
            field = f"{path}.{key}"
            if key not in left or key not in right:
                yield field
            else:
                yield from different_fields(left[key], right[key], field)
    elif isinstance(left, list) and isinstance(right, list):
        for index, (old, new) in enumerate(zip(left, right)):
            yield from different_fields(old, new, f"{path}[{index}]")
        if len(left) != len(right):
            yield f"{path}.length"
    elif normalized_response(left) != normalized_response(right):
        yield path


def compare(scenario_set: str, scenario: dict, cases: list, baseline: Path, target: Path) -> int:
    from compare_read_rpc import CompatClient, normalized_response, typed_response

    if not baseline.is_socket() or not target.is_socket() or baseline.samefile(target):
        raise ValueError("需要指向不同实例的两个 Unix socket")
    c_client, target_client = map(CompatClient, (str(baseline), str(target)))
    failures = 0
    for case in cases:
        method, *params = case["request"]
        raw_c = call_raw(c_client, case["request"])
        raw_target = call_raw(target_client, case["request"])
        pairs = [
            ("冻结响应/C", case["raw"], redact(raw_c)),
            ("C/待测原始响应", raw_c, raw_target),
            (
                "C/待测 Python 响应",
                json.loads(normalized_response(typed_response(c_client, method, params))),
                json.loads(normalized_response(typed_response(target_client, method, params))),
            ),
        ]
        for mode, left, right in pairs:
            fields = list(different_fields(left, right))
            if fields:
                failures += 1
                print(f"{scenario_set}/{case['name']} {method} {mode}：{', '.join(fields)}")
    config = scenario["config"]
    snapshot = scenario["snapshot"]
    print(f"{scenario_set}（{snapshot}，{config}）执行 {len(cases)} 个场景，发现 {failures} 处差异")
    return int(failures != 0)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("scenario_set")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").add_argument("out", type=Path)
    sockets = commands.add_parser("compare")
    sockets.add_argument("baseline", type=Path)
    sockets.add_argument("target", type=Path)
    args = parser.parse_args()

    try:
        scenario, cases = load_scenarios(args.fixtures, args.scenario_set)
        if args.command == "prepare":
            prepare(args.fixtures, scenario, args.out)
            return 0
        return compare(args.scenario_set, scenario, cases, args.baseline, args.target)
    except (KeyError, OSError, ValueError) as error:
        parser.exit(1, f"v2 对拍无法执行：{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
