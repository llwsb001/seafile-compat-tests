#!/usr/bin/env python3
"""Compare SQLite fsck repairs and reopen the result through the real core."""

import argparse
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import subprocess
from tempfile import TemporaryDirectory
import time
import zlib

from compare_permissions import call_raw
from compare_share_writes import server
from compare_sqlite_maintenance import check, cli_arguments, read_output, setup, state, state_changes
from sqlite_v8 import load_fixtures, prepare_copy, record_expected


EMPTY = "0" * 40


def sqlite(root):
    return sqlite3.connect((root / "data/seafile.db").as_uri() + "?mode=ro", uri=True)


def branches(root, repo):
    with closing(sqlite(root)) as db:
        rows = list(db.execute("SELECT repo_id, name, commit_id FROM Branch ORDER BY repo_id, name"))
    head = next((ref for owner, branch, ref in rows if owner == repo and branch == "master"), None)
    return head, [row for row in rows if row[:2] != (repo, "master")]


def object_bytes(root, kind, repo, oid):
    return (root / "data/storage" / kind / repo / oid[:2] / oid[2:]).read_bytes()


def metadata(root, repo, oid):
    data = zlib.decompress(object_bytes(root, "fs", repo, oid))
    check(f"FS 校验 {oid}", oid, hashlib.sha1(data).hexdigest())
    return json.loads(data)


def tree(root, repo, oid, parent=""):
    result = {}
    if oid == EMPTY:
        return result
    directory = metadata(root, repo, oid)
    for entry in directory["dirents"]:
        name = parent + "/" + entry["name"]
        child = entry["id"]
        if stat.S_ISDIR(entry["mode"]):
            result[name] = {"kind": "directory", "empty": child == EMPTY}
            result.update(tree(root, repo, child, name))
        elif stat.S_ISREG(entry["mode"]):
            raw = b""
            if child != EMPTY:
                file = metadata(root, repo, child)
                raw = b"".join(object_bytes(root, "blocks", repo, block) for block in file["block_ids"])
            check(f"{name} 文件长度", entry["size"], len(raw))
            result[name] = {"kind": "file", "id": child, "size": len(raw),
                            "sha256": hashlib.sha256(raw).hexdigest()}
    return result


def current_commit(root, repo, oid):
    if not oid:
        raise ValueError(f"{repo} 没有可读取的分支")
    value = json.loads(object_bytes(root, "commits", repo, oid))
    check("修复提交 ID", oid, value["commit_id"])
    check("修复提交所属库", repo, value["repo_id"])
    return value


def describe_repair(root, repo, head, original, earliest):
    if head == original:
        return {"original_head": original}
    commit = current_commit(root, repo, head)
    if not earliest <= commit["ctime"] <= int(time.time()):
        raise ValueError("修复提交时间不在命令运行范围内")
    files = tree(root, repo, commit["root_id"])
    return {
        "parent": commit["parent_id"], "description": commit["description"],
        "version": commit["version"], "tree": files,
    }


def changes_for_repair(before, after, repo):
    changes = state_changes(before, after)
    additions = {}
    for name, change in list(changes["objects"].items()):
        kind, owner, *_ = name.split("/")
        if owner == repo and kind in ("commits", "fs") and change["before"] is None:
            additions[kind] = additions.get(kind, 0) + 1
            del changes["objects"][name]
    changes["sqlite"].pop("seafile.db/Branch", None)
    return changes | {"added_objects": additions}


def run_cli(binary, root, step):
    env = {key: os.environ[key] for key in ("PATH", "LD_LIBRARY_PATH") if key in os.environ}
    command = [str(binary), *cli_arguments(root, "fsck", step)]
    with closing(sqlite(root)) as locker:
        if step.get("hold_sqlite_read_lock"):
            locker.execute("BEGIN")
            locker.execute("SELECT commit_id FROM Branch").fetchall()
        return subprocess.run(command, cwd=root, capture_output=True, text=True, encoding="utf-8",
                              timeout=45, env=env | {"TZ": "UTC", "LC_ALL": "C"})


def observe(root, profile, binary, core, c_core):
    setup(root, profile)
    repo = profile["repo"]
    original, others = branches(root, repo)
    before = state(root)
    before_head = original
    observed = []
    earliest = int(time.time())
    for step in profile["steps"]:
        result = run_cli(binary, root, step)
        if result.returncode != step["exit_code"]:
            raise ValueError(f"{step['name']} 返回 {result.returncode}\n{result.stdout}\n{result.stderr}")
        output = read_output(step["name"], result, step["output"])
        after = state(root)
        head, other_branches = branches(root, repo)
        check("其它分支", others, other_branches)
        observed.append({
            "name": step["name"], "exit_code": result.returncode, "output": output,
            "head_advanced": before_head != head,
            "repair": describe_repair(root, repo, head, original, earliest),
            "state": changes_for_repair(before, after, repo),
        })
        before, before_head = after, head
        if step.get("hold_sqlite_read_lock"):
            time.sleep(1)
    if "takeover_file" not in profile:
        return {"steps": observed}

    takeover_file = profile["takeover_file"]
    commit = current_commit(root, repo, before_head)
    for process in (core, c_core):
        with server(process, root, require_running=True) as (client, _):
            response = call_raw(client, ["seafile_get_repo", repo])
            value = response["ret"]
            check("重启后主分支", before_head, value["head-cmmt-id"])
            check("重启后根目录", commit["root_id"], value["root"])
            if takeover_file:
                response = call_raw(client, ["seafile_get_file_id_by_path", repo, takeover_file])
                check("接管后读取恢复文件", EMPTY, response["ret"])
    return {"steps": observed, "takeover": {"core_restart": True, "c_handoff": True, "file": takeover_file}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("impl", choices=("c", "go"))
    parser.add_argument("--c-fsck", type=Path, required=True)
    parser.add_argument("--c-core", type=Path, required=True)
    parser.add_argument("--go-fsck", type=Path)
    parser.add_argument("--go-core", type=Path)
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    if args.impl == "go" and (not args.go_fsck or not args.go_core or args.record):
        parser.error("Go 对拍需要 --go-fsck 和 --go-core")
    fixtures = args.fixtures.resolve()
    v2 = load_fixtures(fixtures)
    manifest = fixtures / "repair/fsck-repair.json"
    profiles = json.loads(manifest.read_text(encoding="utf-8"))["profiles"]
    frozen = {} if args.record else json.loads(manifest.with_suffix(".expected.json").read_text(encoding="utf-8"))
    if not profiles:
        raise ValueError("修复场景为空")
    if not args.record:
        check("修复冻结场景", sorted(frozen), sorted(profiles))
    observed = {}
    for name, profile in profiles.items():
        with TemporaryDirectory(prefix="sf-v8-fsck-repair-") as directory:
            roots = [Path(directory) / impl for impl in ("baseline", "candidate")]
            for root in roots:
                prepare_copy(fixtures, v2, root, profile)
            old = observe(roots[0], profile, args.c_fsck.resolve(), args.c_core.resolve(), args.c_core.resolve())
            if not args.record:
                check(f"{name} 冻结 C", frozen[name], old)
            fsck = args.go_fsck if args.impl == "go" else args.c_fsck
            core = args.go_core if args.impl == "go" else args.c_core
            new = observe(roots[1], profile, fsck.resolve(), core.resolve(), args.c_core.resolve())
            check(f"{name} C 与待测", old, new)
        observed[name] = old
        print(f"fsck-repair/{name}：C/{args.impl.capitalize()} 通过 {len(new['steps'])} 条命令")
    if args.record:
        record_expected(args.record, observed)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
