#!/usr/bin/env python3
"""Compare SQLite share mutations and hand the written data back to C."""

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager, nullcontext
import json
import os
from pathlib import Path
import socket
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier
import time

from compare_permissions import call_raw, different_fields, load_scenarios, prepare, read_json, sha256
from compare_read_rpc import CompatClient, typed_response


SHARE_QUERIES = {
    "SharedRepo": "SELECT repo_id, from_email, to_email, permission FROM SharedRepo",
    "RepoGroup": "SELECT repo_id, group_id, user_name, permission FROM RepoGroup",
    "InnerPubRepo": "SELECT repo_id, permission FROM InnerPubRepo",
}
UNCHANGED_TABLES = ("Repo", "Branch", "RepoOwner", "VirtualRepo")
UNKNOWN_REPO = "00000000-0000-0000-0000-000000000000"
BASELINE_COMMIT = "fa46d4c43a9a23ff2f70acf92c14e6cb28955664"


class RecordingClient(CompatClient):
    def call_remote_func_sync(self, request):
        response = super().call_remote_func_sync(request)
        self.response = json.loads(response)
        return response


def check(label, expected, actual):
    fields = list(different_fields(expected, actual))
    if fields:
        raise ValueError(f"{label}：{', '.join(fields)}")


def open_readonly(root: Path):
    return sqlite3.connect((root / "data/seafile.db").as_uri() + "?mode=ro", uri=True)


def share_rows(root: Path) -> dict:
    with closing(open_readonly(root)) as db:
        return {table: Counter(db.execute(query)) for table, query in SHARE_QUERIES.items()}


def changes(before: dict, after: dict) -> dict:
    result = {}
    for table in before:
        added = after[table] - before[table]
        removed = before[table] - after[table]
        if added or removed:
            result[table] = {
                "added": sorted((list(row) for row in added.elements()), key=json.dumps),
                "removed": sorted((list(row) for row in removed.elements()), key=json.dumps),
            }
    return result


def library_state(root: Path):
    with closing(open_readonly(root)) as db:
        tables = {table: Counter(db.execute(f"SELECT * FROM {table}")) for table in UNCHANGED_TABLES}
    storage = root / "data/storage"
    objects = {str(path.relative_to(storage)): sha256(path) for path in storage.rglob("*") if path.is_file()}
    if not objects:
        raise ValueError("样本没有对象")
    return tables, objects


def server_command(binary: Path, root: Path, pipe: Path, *, writes: bool, ccnet: bool):
    args = [str(binary), "-f", "-F", str(root), "-d", str(root / "data"), "-p", str(pipe)]
    if ccnet:
        args.extend(("-c", str(root / "ccnet")))
    if writes:
        args.append("--enable-share-writes")
    return args


def rpc_socket_ready(endpoint: Path) -> bool:
    if not endpoint.is_socket():
        return False
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(0.1)
        try:
            probe.connect(str(endpoint))
        except (ConnectionRefusedError, FileNotFoundError, TimeoutError):
            return False
    return True


@contextmanager
def server(
    binary: Path, root: Path, *, writes: bool = False, ccnet: bool = True,
    env_overrides: dict[str, str] | None = None, extra_args: tuple[str, ...] = (),
    require_running: bool = False,
):
    # A fresh pipe directory keeps a prior server's socket from satisfying readiness.
    with TemporaryDirectory(prefix="rpc-", dir=root) as directory:
        pipe = Path(directory)
        endpoint = pipe / "seafile.sock"
        log = pipe / "server.log"
        env = {**os.environ, "JWT_PRIVATE_KEY": "fixture-only-key", "SEAFILE_LOG_TO_STDOUT": "true"}
        if env_overrides:
            env.update(env_overrides)
        with log.open("w") as output, subprocess.Popen(
            [*server_command(binary, root, pipe, writes=writes, ccnet=ccnet), *extra_args],
            env=env, stdout=output, stderr=subprocess.STDOUT,
        ) as proc:
            try:
                deadline = time.monotonic() + 10
                while proc.poll() is None and time.monotonic() < deadline:
                    if rpc_socket_ready(endpoint):
                        try:
                            yield RecordingClient(str(endpoint)), endpoint
                        except ConnectionRefusedError as error:
                            raise ValueError(f"{binary} 回放连接失败\n{log.read_text()[-4000:]}") from error
                        if require_running and proc.poll() is not None:
                            raise ValueError(f"{binary} 意外退出（{proc.returncode}）\n{log.read_text()[-4000:]}")
                        return
                    time.sleep(0.05)
                raise ValueError(f"{binary} 启动失败\n{log.read_text()[-4000:]}")
            finally:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()


@contextmanager
def hold_write_lock(root: Path):
    with closing(sqlite3.connect(root / "data/seafile.db", timeout=0)) as db:
        db.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            db.rollback()


def permissions(client, watches: list) -> list:
    return [call_raw(client, ["check_permission", repo, user]) for repo, user in watches]


def replay(client, root: Path, steps: list, watch: list):
    if not steps:
        raise ValueError("写入步骤为空")
    for step in steps:
        method, *params = step["request"]
        before = share_rows(root)
        lock = hold_write_lock(root) if step.get("lock") else nullcontext()
        with lock:
            typed = None
            if step.get("raw"):
                raw = call_raw(client, step["request"])
            else:
                client.response = None
                typed = typed_response(client, method, params)
                raw = client.response
                if raw is None:
                    raise ValueError(f"{method} 没有原始响应")
            after = share_rows(root)
            if step.get("lock") and (raw.get("ret") != -1 or after != before):
                raise ValueError(f"{step['name']} 未观察到持锁失败或失败后分享行变化")
            yield {
                "name": step["name"], "raw": raw, "python": typed,
                "changes": changes(before, after), "permissions": permissions(client, watch),
            }


def run_sequence(root: Path, baseline: Path, binary: Path, plan: dict, *, writes: bool):
    initial = library_state(root)
    with server(binary, root, writes=writes) as (client, _):
        sequence = list(replay(client, root, plan["steps"], plan["watch"]))
        final_permissions = permissions(client, plan["watch"])
        final_rows = share_rows(root)
    with server(binary, root, writes=writes) as (client, _):
        check("重启后权限", final_permissions, permissions(client, plan["watch"]))
        if share_rows(root) != final_rows:
            raise ValueError("重启后分享表发生变化")
    with server(baseline, root) as (client, _):
        check("C 接管后的权限", final_permissions, permissions(client, plan["watch"]))
        if share_rows(root) != final_rows:
            raise ValueError("C 接管后分享表发生变化")
        handoff = list(replay(client, root, plan["handoff"], plan["watch"]))
    if library_state(root) != initial:
        raise ValueError("库、分支、虚拟库、所有者或对象清单发生变化")
    return {"sequence": sequence, "handoff": handoff}


def go_checks(root: Path, binary: Path, plan: dict, symbols: dict):
    initial = share_rows(root)
    valid = plan["concurrent"][0]
    for ccnet in (False, True):
        with server(binary, root, ccnet=ccnet) as (client, _):
            if call_raw(client, valid).get("err_code") != 500 or share_rows(root) != initial:
                raise ValueError("默认启动时提供了分享写入")
            if ccnet:
                check("默认启动时权限仍可读", {"ret": "rw"},
                      call_raw(client, ["check_permission", symbols["repo"], symbols["owner"]]))
            else:
                check("默认启动时库所有者仍可读", {"ret": symbols["owner"]},
                      call_raw(client, ["seafile_get_repo_owner", symbols["repo"]]))

    failure = subprocess.run(
        server_command(binary, root, root, writes=True, ccnet=False),
        capture_output=True, text=True, timeout=5,
    )
    if failure.returncode == 0 or "-c" not in failure.stderr:
        raise ValueError("启用写入且缺少 -c 时没有报告启动错误")

    with server(binary, root, writes=True) as (client, endpoint):
        # Each enabled mutation is exercised against both out-of-scope IDs.
        for request in plan["scope"]:
            method = request[0]
            index = 2 if method == "set_group_repo_permission" else 1
            for repo in (symbols["virtual"], UNKNOWN_REPO):
                denied = request.copy()
                denied[index] = repo
                raw = call_raw(client, denied)
                if raw.get("ret") != -1 or raw.get("err_code") != 503 or share_rows(root) != initial:
                    raise ValueError(f"{method} 没有拒绝范围外写入")
        concurrent = plan["concurrent"]
        barrier = Barrier(len(concurrent))

        def send(request):
            writer = CompatClient(str(endpoint))
            barrier.wait(timeout=5)
            return call_raw(writer, request)

        with ThreadPoolExecutor(max_workers=len(concurrent)) as pool:
            responses = list(pool.map(send, concurrent))
        result = changes(initial, share_rows(root))
        table = plan["concurrent_table"]
        if set(result) != {table} or result[table]["removed"] or len(result[table]["added"]) != 1:
            raise ValueError(f"{table} 并发写入后的行数不符合预期")
        row = result[table]["added"][0]
        check("并发写入后的分享键", valid[1:-1], row[:-1])
        permission = row[-1]
        if permission not in {request[-1] for request in concurrent}:
            raise ValueError(f"{table} 并发写入后的权限不属于合法串行结果")
        if table == "RepoGroup":
            check("并发群组返回值", [{"ret": -1}, {"ret": 0}], sorted(responses, key=lambda r: r["ret"]))
            winner = responses.index({"ret": 0})
            check("并发群组最终权限", concurrent[winner][-1], permission)
        else:
            check("并发写入返回值", [{"ret": 0}] * len(concurrent), responses)
        check("并发写入后的权限", {"ret": None if plan.get("cloud") else permission},
              call_raw(client, ["check_permission", symbols["repo"], plan["concurrent_user"]]))


def substitute(value, symbols):
    if isinstance(value, str) and value.startswith("$"):
        return symbols[value[1:]]
    if isinstance(value, list):
        return [substitute(item, symbols) for item in value]
    if isinstance(value, dict):
        return {key: substitute(item, symbols) for key, item in value.items()}
    return value


def frozen_plans(fixtures: Path):
    manifest = read_json(fixtures / "manifest.json")
    v2 = fixtures.parent / "v2"
    if manifest["fixture"] != "v3" or manifest["c_commit"] != BASELINE_COMMIT:
        raise ValueError("v3 基线版本不匹配")
    if sha256(v2 / "manifest.json") != manifest["v2_manifest_sha256"]:
        raise ValueError("v2 清单 SHA-256 不匹配")
    symbols = manifest["symbols"]
    return v2, {name: substitute(plan, symbols) for name, plan in manifest["scenarios"].items()}, symbols


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("scenario_set", choices=("personal", "group", "public", "all"))
    parser.add_argument("baseline", type=Path)
    parser.add_argument("target_impl", choices=("c", "go"))
    parser.add_argument("target", type=Path, nargs="?")
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    try:
        socket.setdefaulttimeout(8)
        if args.target_impl == "go" and (args.target is None or args.record):
            parser.error("C 对 Go 需要待测 Go 二进制，冻结响应必须用 C 生成")
        baseline = args.baseline.resolve(strict=True)
        target = args.target.resolve(strict=True) if args.target_impl == "go" else baseline
        v2, plans, symbols = frozen_plans(args.fixtures.resolve())
        selected = {name: plan for name, plan in plans.items()
                    if args.scenario_set == "all" or plan["suite"] == args.scenario_set}
        if not selected:
            raise ValueError("无可执行场景")
        expected = {} if args.record else read_json(args.fixtures / "expected.json")
        result = {}
        for name, plan in selected.items():
            scenario, _ = load_scenarios(v2, plan["snapshot"])
            with TemporaryDirectory(prefix="sf-share-", dir="/tmp") as directory:
                work = Path(directory)
                for role in ("baseline", "target"):
                    prepare(v2, scenario, work / role)
                old = run_sequence(work / "baseline", baseline, baseline, plan, writes=False)
                new = run_sequence(work / "target", baseline, target, plan, writes=args.target_impl == "go")
                if not args.record:
                    check(f"{name} 冻结响应与 C", expected[name], old)
                check(f"{name} C 与待测实例", old, new)
                if args.target_impl == "go":
                    prepare(v2, scenario, work / "go-only")
                    go_checks(work / "go-only", target, plan, symbols)
                steps = len(new["sequence"]) + len(new["handoff"])
                print(f"{name}：{steps} 个写入步骤零差异，重启和 C 接管通过")
                result[name] = old
        if args.record:
            with args.record.open("x", encoding="utf-8") as output:
                output.write("{\n")
                for i, (name, report) in enumerate(result.items()):
                    if i:
                        output.write(",\n")
                    output.write(f"  {json.dumps(name)}: {{\n")
                    for j, (phase, steps) in enumerate(report.items()):
                        if j:
                            output.write(",\n")
                        output.write(f"    {json.dumps(phase)}: [\n")
                        output.write(",\n".join("      " + json.dumps(step, ensure_ascii=False) for step in steps))
                        output.write("\n    ]")
                    output.write("\n  }")
                output.write("\n}\n")
        return 0
    except (KeyError, OSError, ValueError, sqlite3.Error, subprocess.TimeoutExpired) as err:
        parser.exit(1, f"分享写入对拍失败：{err}\n")


if __name__ == "__main__":
    raise SystemExit(main())
