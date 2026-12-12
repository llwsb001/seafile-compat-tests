"""普通 v1 库的并发新增。候选与两份同后端原版各自校验竞争胜者、双亲和冲突副本。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import runpy
import select
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
import zlib

HERE = Path(__file__).resolve().parent
paths = SimpleNamespace(**runpy.run_path(str(HERE / "empty_paths_fixture.py")))
first, cc, share, v1, require = paths.first, paths.cc, paths.share, paths.v1, paths.require
AUTHORS = ("left@example.test", "right@example.test")
ROUNDS = (
    ("distinct", (paths.DIR, "alpha"), (paths.EMPTY, "beta")),
    ("common", (paths.PARENTS, "common/x"), (paths.PARENTS, "common/y")),
    ("identical", (paths.EMPTY, "same"), (paths.EMPTY, "same")),
    ("conflict", (paths.DIR, "mix.txt"), (paths.EMPTY, "mix.txt")),
)


@contextmanager
def mysql_branch_lock(db):
    """只对本次临时 MySQL 持有行锁，两个写请求仍可读取相同旧 head。"""
    args = ["docker", "exec", "-i", "-e", "MYSQL_PWD", db.container_id, "mysql", "--protocol=TCP",
            "-h127.0.0.1", "-u", db.env["SEAFILE_MYSQL_DB_USER"], "--unbuffered", "--batch",
            "--skip-column-names", "seafile_db"]
    env = {**os.environ, "MYSQL_PWD": db.env["SEAFILE_MYSQL_DB_PASSWORD"]}
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env) as proc:
        try:
            proc.stdin.write(b"START TRANSACTION; SELECT COUNT(*) FROM Branch FOR UPDATE;\n")
            proc.stdin.flush()
            require(select.select([proc.stdout], [], [], 10)[0] and proc.stdout.readline().strip() == b"2",
                    "未锁住模板及目标分支")
            yield
        finally:
            try:
                proc.communicate(b"ROLLBACK;\n", timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
            require(proc.returncode == 0, "未正常释放 MySQL 分支锁")


def send(api, server, db, number, requests):
    payload = {"pid": server.evidence["pid"], "requests": requests, "round": number, "sqlite": db is None}
    probe = HERE / "empty_paths_concurrent_probe.py"
    if db is None:
        return server.run(probe, payload)
    with ThreadPoolExecutor(max_workers=1) as pool:
        with mysql_branch_lock(db):
            work = pool.submit(server.run, probe, payload)
            api.docker("exec", server.container_id, "sh", "-ec",
                       'until test -f "/tmp/race-ready-$1"; do sleep 0.02; done', "wait", str(number),
                       timeout=7)
        return work.result()


def parents(raw, requests, old, conflict):
    require(len(raw) == 3 and all(v1.commit_id(text.encode()) == oid for oid, text in raw.items()),
            "新增提交数量或复算 ID 不符")
    commits = {oid: json.loads(text) for oid, text in raw.items()}
    for oid, c in commits.items():
        require(c["commit_id"] == oid and c["repo_id"] == requests[0][1]
                and raw[oid] == json.dumps(c, ensure_ascii=False), "提交字节或归属不符")
    merges = [c for c in commits.values() if c.get("new_merge") == 1]
    require(len(merges) == 1 and bool(merges[0].get("conflict")) == conflict, "合并或冲突标志不符")
    merge = merges[0]
    ids = [merge["parent_id"], merge["second_parent_id"]]
    require(len(set(ids)) == 2 and set(ids) == set(commits) - {merge["commit_id"]}, "合并父链错误")
    first_parent, second_parent = map(commits.get, ids)
    require(merge["creator_name"] == second_parent["creator_name"]
            and {p["creator_name"] for p in (first_parent, second_parent)} == set(AUTHORS),
            "提交者或第一、第二父提交顺序不符")
    for p in (first_parent, second_parent):
        method, _, _, name, _ = requests[AUTHORS.index(p["creator_name"])]
        description = f'Added "{name}"' if method == paths.EMPTY else f'Added directory "{name}"'
        require(p["description"] == description and p["parent_id"] == old and p["second_parent_id"] is None
                and p["ctime"] <= merge["ctime"], "并发请求未从同一基点分别建立提交")
    return merge


def check_listing(name, merge, entries):
    names = [e["obj-name"] for e in entries]
    expected = ["z-已有.txt", "beta", "alpha"]
    description = "Auto merge by system"
    if name == "common":
        expected = ["y", "x"]
    elif name in ("identical", "conflict"):
        expected += ["same", "common"]
    if name == "conflict":
        author = merge["creator_name"]
        conflicts = [n for n in names if re.fullmatch(
            r"mix \(SFConflict " + re.escape(author) + r" \d{4}(?:-\d\d){5}\)\.txt", n)]
        require(len(conflicts) == 1, "冲突副本的名称、时间格式或提交者不符")
        other = conflicts[0]
        expected += ["mix.txt", other]
        modes = {e["obj-name"]: e["mode"] for e in entries}
        require(modes[other] == (0o100644 if author == AUTHORS[1] else 0o40000)
                and modes[other] != modes["mix.txt"], "文件目录冲突保留了错误一侧")
        if author == AUTHORS[1]:
            description = f'Added or modified "{other}".\n'
    for entry in entries:
        leaf = entry["obj-name"]
        if leaf in ("z-已有.txt", "common"):
            continue
        require(entry["obj-id"] == v1.ZERO, "空目录或文件没有使用全零 ID")
        if leaf in ("alpha", "x", "y", "same", "beta"):
            require(entry["mode"] == (0o100644 if leaf in ("same", "beta") else 0o40000),
                    "合并后的目录项类型不符")
    require(merge["description"] == description and names == sorted(expected, reverse=True),
            "合并描述或目录内容不符")


def verify_export(root, repo, expected):
    """停服导出后重新读两条父链的提交及可达对象，包括未成为首父的那一侧。"""
    storage = root / "seafile-data/storage"

    def read(kind, oid):
        require(re.fullmatch("[0-9a-f]{40}", oid), f"{kind} ID 无效")
        path = storage / kind / repo / oid[:2] / oid[2:]
        require(path.is_file(), f"停服后缺少 {kind} 对象 {oid}")
        return path.read_bytes()

    roots = set()
    for oid, text in expected.items():
        data = read("commits", oid)
        # 父 ID 不参与提交散列，必须同时比较原文。
        require(data == text.encode() and v1.commit_id(data) == oid, "停服后提交原文或 ID 改变")
        roots.add(json.loads(data)["root_id"])
    seen = {v1.ZERO}
    while roots:
        oid = roots.pop()
        if oid in seen:
            continue
        decoder = zlib.decompressobj()
        data = decoder.decompress(read("fs", oid))
        require(decoder.eof and not decoder.unused_data and v1.sha1(data) == oid,
                "停服后 FS 压缩流或 ID 不符")
        seen.add(oid)
        obj = json.loads(data)
        if obj["type"] == 3:
            roots.update(entry["id"] for entry in obj["dirents"])
        else:
            require(obj["type"] == 1, "未知 FS 对象类型")
            for block in obj["block_ids"]:
                require(v1.sha1(read("blocks", block)) == block, "停服后块 ID 不符")


def race(session, number, repo, old, cases, expected):
    name, *ops = ROUNDS[number]
    requests = [[method, repo, "/docs", leaf, user] for (method, leaf), user in zip(ops, AUTHORS, strict=True)]
    result = send(session.api, session.server, session.db, number, requests)
    for i, (call, request) in enumerate(zip(result["calls"], requests, strict=True)):
        require(call["request"] == session.api.digest(request), "并发请求内容不符")
        call["request"] = request
        first.record(session.api, cases, f"{name}-{i}", call, {"ret": 0})
    merge = parents(result["commits"], requests, old, name == "conflict")
    require(expected.keys().isdisjoint(result["commits"]), "并发提交覆盖已有历史")
    expected.update(result["commits"])
    head = merge["commit_id"]
    path = "/docs/common" if name == "common" else "/docs"
    calls, rows = session.probe([paths.POP] * 3 + [[first.LIST, repo, head, path]], inspect=True)
    require(first.target(rows, "Branch", repo)[3] == head, "实际 master 未指向合并提交")
    events = [json.loads(call["text"])["ret"] for call in calls[:3]]
    require(events[2] is None and {e["content"] for e in events[:2]} == {
        json.dumps({"msg_type": "repo-update", "repo_id": repo, "commit_id": cid})
        for cid in (head, merge["parent_id"])}, "更新事件未精确对应两次发布")
    entries = json.loads(calls[-1]["text"])["ret"]
    check_listing(name, merge, entries)
    return {"name": name, "base": old, "head": head, "parent": merge["parent_id"],
            "second_parent": merge["second_parent_id"], "conflict": bool(merge.get("conflict")),
            "commits_sha256": session.api.digest(result["commits"])}, calls[-1]["text"]


def run_copy(api, backend, seed, factory, programs):
    with TemporaryDirectory(prefix="concurrent-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        tmp = Path(tmp)
        current, after, final = tmp / "input", tmp / "after", tmp / "final"
        shutil.copytree(seed.root, current)
        after.mkdir()
        final.mkdir()
        result = {"processes": [], "cases": [], "merges": []}
        if db is not None:
            db.restore(seed.snapshot)
            require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == seed.info["mysql_image"],
                    "MySQL 恢复实例与造数镜像不符")
            result["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(result["mysql_uuid"] != seed.info["mysql_uuid"], "复用了造数数据库")
        require(first.stopped(api, current, db) == (seed.rows, seed.info["other_sha256"])
                and api.storage_manifest(current) == seed.info["storage"], "初始快照不符")
        result["input_sha256"] = api.digest([share.database(api, current, db), seed.info["storage"]])
        repo, head = seed.history.repo, seed.history.head
        expected = {c["commit_id"]: json.dumps(c, ensure_ascii=False) for c in seed.history.commits}
        with (factory or api.CServer)(current, db) as server:
            result["processes"].append(share.identify(api, server, backend, db, factory is None, programs))
            session = paths.Session(api, server, db, seed.history, seed.rows)
            for number in range(len(ROUNDS)):
                merge, listing = race(session, number, repo, head, result["cases"], expected)
                result["merges"].append(merge)
                head = merge["head"]
            result["frames_sha256"] = api.digest(session.frames)
            server.stop_and_export(after)
        verify_export(after, repo, expected)
        result["storage"] = api.storage_manifest(after)
        with api.CServer(after, db) as server:
            result["processes"].append(share.identify(api, server, backend, db, True, programs))
            session = paths.Session(api, server, db, seed.history, seed.rows)
            calls, rows = session.probe([[first.LIST, repo, head, "/docs"],
                                         [paths.EMPTY, repo, "/docs", "handoff.txt", v1.OWNER]], inspect=True)
            require(calls[0]["text"] == listing, "原版接管未能读回合并后的目录")
            first.record(api, result["cases"], "handoff", calls[1], {"ret": 0})
            new = first.target(rows, "Branch", repo)[3]
            deadline = time.monotonic() + 30
            while first.target(rows, "RepoSize", repo)[3] != new:
                require(time.monotonic() < deadline, "接管后统计未追上分支")
                time.sleep(0.1)
                _, rows = session.probe(inspect=True)
            require(first.target(rows, "RepoFileCount", repo)[2] == 5 and first.target(rows, "RepoSize", repo)[2] == 14,
                    "接管后文件数量或大小不符")
            server.stop_and_export(final)
        data = (final / "seafile-data/storage/commits" / repo / new[:2] / new[2:]).read_bytes()
        require(new not in expected and v1.commit_id(data) == new and json.loads(data)["parent_id"] == head,
                "接管后父链不符")
        expected[new] = data.decode()
        verify_export(final, repo, expected)
        result["handoff"] = new
        return result


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "版本或后端不符")
    programs = {}
    with TemporaryDirectory(prefix="empty-concurrent-") as tmp:
        seed = first.prepare(replay, backend, Path(tmp), programs, sql_dir)
        copies = [run_copy(replay, backend, seed, None, programs) for _ in range(2)]
        identity = {"backend": backend, "container": seed.info["process"]["container"]}
        digest = cc.compare(replay, copies, identity)
        if candidate is not None:
            copies.append(run_copy(replay, backend, seed, candidate, programs))
            cc.compare(replay, copies, identity)
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": paths.create.CLIENT_SHA256,
                "programs": programs, "source": seed.info, "sha256": digest,
                "calls": len(copies[0]["cases"]), "cases": copies[0]["cases"],
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
