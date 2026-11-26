#!/usr/bin/env python3
"""Compare SQLite observers while submitting the same timed Web writes."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
from hashlib import sha256
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time

from check_fileserver_seahub import MIB, OWNER, PASSWORD, login, resources, upload, web_download
from check_fileserver_sync_client import await_condition, expect
from check_sqlite_release_load import (
    BASELINE_COMMIT, Profile, digest, existing, file_id, host_details,
    init_instance, installed_release, lock_probe, monitor, runtime,
)
from compare_fileserver import virtual_projections
from compare_share_writes import check
from verify_fixtures import load_json, walk_fs


ARMS = {
    "c": ("A", "B", "C"),
    "go": ("queue-on", "queue-off"),
}
PASSES = 3
INTERVAL = 1.0
WRITES_PER_REPO = 8
OBSERVATION_SECONDS = 12
PROFILE = Profile()


def validate_lock_probe(workspace):
    writer_code = """
import sqlite3, sys
with sqlite3.connect(sys.argv[1]) as db:
    db.execute('BEGIN IMMEDIATE')
    db.execute('INSERT INTO probe VALUES (1)')
    print('ready', flush=True)
    sys.stdin.readline()
"""
    results = {}
    for journal in ("DELETE", "WAL"):
        path = workspace / (journal + ".db")
        with closing(sqlite3.connect(path)) as db:
            check("日志模式", journal.lower(), db.execute(f"PRAGMA journal_mode={journal}").fetchone()[0])
            db.execute("CREATE TABLE probe (value INTEGER)")
        before = lock_probe(path, 20)
        with subprocess.Popen([sys.executable, "-c", writer_code, str(path)],
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as writer:
            try:
                check("外部写事务已经开启", "ready\n", writer.stdout.readline())
                while_held = lock_probe(path, 20)
            finally:
                writer.communicate("\n", timeout=5)
        check("外部写事务退出码", 0, writer.returncode)
        after = lock_probe(path, 20)
        check("探针识别持锁与释放", [False, True, False], [before[1], while_held[1], after[1]])
        with closing(sqlite3.connect(path)) as db:
            check("探针期间外部提交保留", [(1,)], db.execute("SELECT value FROM probe").fetchall())
        results[journal] = {"before_ms": before[0], "held_ms": while_held[0], "after_ms": after[0]}
    return results


def database_state(root, repos, *, read_queue):
    path = root / "data/seafile.db"
    identifiers = list(repos.values())
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as db:
        rows = db.execute(
            """SELECT Branch.repo_id, commit_id, base_commit, size, file_count, head_id
               FROM Branch LEFT JOIN VirtualRepo USING (repo_id)
               LEFT JOIN RepoSize USING (repo_id) LEFT JOIN RepoFileCount USING (repo_id)
               WHERE Branch.name = 'master' AND Branch.repo_id IN (?, ?, ?)""",
            identifiers,
        ).fetchall()
        pending = db.execute("SELECT count(*) FROM GoFileWriteQueue").fetchone()[0] if read_queue else None
        return {"journal": db.execute("PRAGMA journal_mode").fetchone()[0], "pending": pending,
                "heads": {repo: dict(zip(("head", "base", "size", "files", "stats_head"), values))
                          for repo, *values in rows}}


def check_final(root, repos, payloads, *, go):
    state = database_state(root, repos, read_queue=go)
    check("已测试库的持久 head", sorted(repos.values()), sorted(state["heads"]))
    projection = virtual_projections(root, {"view": repos["view"]})["view"]
    check("视图对应 base 和原库 head", [True, True], [projection["matches_base"], projection["matches_origin"]])
    for label in ("web", "origin"):
        payload = payloads["view" if label == "origin" else label]
        row = state["heads"][repos[label]]
        check(f"{label} 数量、字节和统计 head",
              [WRITES_PER_REPO, len(payload) * WRITES_PER_REPO, row["head"]],
              [row["files"], row["size"], row["stats_head"]])
    if go:
        check("Go 队列已排空", 0, state["pending"])
    return state


def check_persisted_files(root, repos, state, payloads):
    storage = root / "data/storage"
    trees = {}
    for label, prefix, kind in (("web", "", "web"), ("origin", "view/", "view")):
        repo = repos[label]
        commit = load_json(storage, "commits", repo, state["heads"][repo]["head"])
        actual = sorted((path, size) for path, size, entry_kind in walk_fs(storage, repo, commit["root_id"])
                        if entry_kind == "file")
        expected = [(f"{prefix}{kind}-{index}.bin", len(payloads[kind])) for index in range(WRITES_PER_REPO)]
        check(f"{label} 已落盘文件树", sorted(expected), actual)
        trees[label] = actual
    return trees


def observe(start, read, results):
    ticks = int(OBSERVATION_SECONDS * 1000 / PROFILE.poll_ms)
    for tick in range(ticks):
        planned = tick * PROFILE.poll_ms / 1000
        time.sleep(max(0, start + planned - time.monotonic()))
        started = time.monotonic() - start
        point = {"planned_s": planned, "started_s": started}
        try:
            point["result"] = read(started)
        except (ValueError, OSError, sqlite3.Error) as error:
            point["error"] = str(error)
        point["elapsed_s"] = time.monotonic() - start - started
        results.append(point)


def timed_upload(start, planned, repo, auth, filename, payload):
    time.sleep(max(0, start + planned - time.monotonic()))
    started = time.monotonic() - start
    result = {"repo": repo, "path": filename, "planned_s": planned, "started_s": started,
              "sha256": sha256(payload).hexdigest()}
    try:
        upload(repo, auth, filename, payload)
    except (ValueError, OSError) as error:
        result["error"] = str(error)
    result["finished_s"] = time.monotonic() - start
    return result


def scheduled_load(root, rpc, pids, arm, result):
    go = arm.startswith("queue-")
    expect(rpc, "add_emailuser", OWNER, PASSWORD, 0, 1)
    repos = {label: expect(rpc, "seafile_create_repo", label, "probe", OWNER, None, 2, None, None)
             for label in ("web", "origin")}
    check("创建虚拟库目录", 0, expect(rpc, "seafile_mkdir_with_parents", repos["origin"], "/", "view", OWNER))
    repos["view"] = expect(rpc, "create_virtual_repo", repos["origin"], "/view", "view", "probe", OWNER, "")
    auth = login()
    result["repos"] = repos
    payloads = {"web": bytes(range(256)) * (2 * MIB // 256), "view": b"sqlite probe content\n"}
    sampling = monitor(root, pids, PROFILE, sample_queue=arm == "queue-on") if (
        arm == "A" or go
    ) else nullcontext([])
    start = time.monotonic() + 0.25
    result["clock"] = {"monotonic_start_s": start, "unix_start_s": time.time() + start - time.monotonic()}

    def origin_lookup(elapsed):
        index = min(WRITES_PER_REPO - 1, int(elapsed // INTERVAL))
        return file_id(rpc, repos["origin"], f"/view/view-{index}.bin")

    writes = []
    with (sampling as metrics, ThreadPoolExecutor(max_workers=2) as observers,
          ThreadPoolExecutor(max_workers=2) as writers):
        result["sampling"] = metrics
        observations = [observers.submit(observe, start, origin_lookup, result["rpc"])]
        if arm != "C":
            observations.append(observers.submit(
                observe, start, lambda _: database_state(root, repos, read_queue=False), result["sql"],
            ))
        for index in range(WRITES_PER_REPO):
            for label, offset in (("web", 0), ("view", 0.15)):
                writes.append(writers.submit(timed_upload, start, INTERVAL * index + offset,
                                             repos[label], auth, f"{label}-{index}.bin", payloads[label]))
        result["writes"] = [future.result() for future in writes]
        for observation in observations:
            observation.result()
    result["max_write_delay_s"] = max(write["started_s"] - write["planned_s"] for write in result["writes"])
    errors = [write for write in result["writes"] if "error" in write]
    if errors:
        result["errors"].append(f"{len(errors)} 次 Web 写入失败")

    def verify():
        try:
            result["online_final"] = check_final(root, repos, payloads, go=go)
            return True
        except (ValueError, OSError, sqlite3.Error) as error:
            result["convergence_error"] = str(error)
            return False

    drained_at = time.monotonic()
    try:
        await_condition(verify)
        result.pop("convergence_error", None)
        result["settle_wait_s"] = time.monotonic() - drained_at
    except ValueError:
        result["errors"].append(result["convergence_error"])
    for write in result["writes"]:
        if "error" not in write:
            label = "view" if write["repo"] == repos["view"] else "web"
            web_download(write["repo"], auth, write["path"], payloads[label])
            if label == "view":
                web_download(repos["origin"], auth, "view/" + write["path"], payloads[label])
    return payloads


def attempt(args, arm, output):
    result = {"arm": arm, "errors": [], "rpc": [], "sql": [], "writes": []}
    output.mkdir()
    go = args.mode == "go"
    with TemporaryDirectory(prefix="sf-probe-", dir="/tmp") as directory:
        workspace = Path(directory)
        root = workspace / "server"
        try:
            init_instance(args, root, workspace)
            with resources(args, root, workspace), runtime(args, root, workspace, go=go) as (rpc, pids):
                payloads = scheduled_load(root, rpc, pids, arm, result)
            result["offline"] = database_state(root, result["repos"], read_queue=go)
            check_final(root, result["repos"], payloads, go=go)
            result["offline"]["trees"] = check_persisted_files(root, result["repos"], result["offline"], payloads)
            with closing(sqlite3.connect(root / "data/seafile.db")) as db:
                check("停服后 SQLite 完整性", [("ok",)], db.execute("PRAGMA integrity_check").fetchall())
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
            result["errors"].append(str(error))
        result["sqlite_messages"] = []
        logs = (*workspace.glob("*.log"), *root.glob("rpc-*/*.log"), *root.glob("logs/*.log"))
        for path in sorted(logs):
            relative = path.relative_to(workspace)
            target = output / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(path, target)
            for line in target.read_text(errors="replace").splitlines():
                if any(term in line.lower() for term in ("database is locked", "database is deadlocked", "sqlite_busy")):
                    result["sqlite_messages"].append({"log": str(relative), "line": line})
    (output / "attempt.json").write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n")
    status = str(result["errors"]) if result["errors"] else "通过"
    print(f"{output.name} {status}", flush=True)
    return {"arm": arm, "errors": result["errors"], "sqlite_errors": len(result["sqlite_messages"]),
            "directory": output.name}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=ARMS, required=True)
    for name in ("fixtures", "client", "notification", "seahub", "seahub-python"):
        parser.add_argument("--" + name, required=True, type=existing)
    for name in ("baseline", "seahub-db", "go-install", "archive"):
        parser.add_argument("--" + name, type=existing)
    parser.add_argument("--archive-sha256")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    if args.mode == "c" and args.baseline is None:
        parser.error("C 对照需要 --baseline")
    if args.mode == "go" and not all((args.go_install, args.archive, args.archive_sha256)):
        parser.error("Go 对照需要 --go-install、--archive 和 --archive-sha256")
    args.output.mkdir()
    with TemporaryDirectory(prefix="sf-lock-probe-") as directory:
        calibration = validate_lock_probe(Path(directory))
    report = {"mode": args.mode, "host": host_details(), "calibration": calibration,
              "c_source": BASELINE_COMMIT if args.mode == "c" else None,
              "c_binary_sha256": digest(args.baseline) if args.mode == "c" else None,
              "candidate": installed_release(args) if args.mode == "go" else None, "attempts": []}
    for index in range(PASSES):
        arms = ARMS[args.mode]
        for arm in arms[index % len(arms):] + arms[:index % len(arms)]:
            report["attempts"].append(attempt(args, arm, args.output / f"{index + 1}-{arm}"))
    (args.output / "summary.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n")
    if any(item["errors"] for item in report["attempts"]):
        parser.exit(1, "存在失败尝试，详见 summary.json 和每轮日志\n")


if __name__ == "__main__":
    main()
