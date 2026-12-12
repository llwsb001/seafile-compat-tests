"""对照冻结 v8 删库、回收站清理、恢复与原版续写。所有写入在独立副本执行。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import runpy
import shutil
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from uuid import UUID
import zlib

HERE = Path(__file__).resolve().parent
sql = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_rows.py")))
first, target, require = sql.first, sql.target, sql.require
share, v1 = first.share, first.v1
cc, PHASES, WRITES = share.cc, share.PHASES, sql.WRITES
CLIENT_SHA256 = "a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52"
SUITES = {
    "repo-trash": ("10072053f7bbfc98e47e7122bede01f8b324126bed51fdd5a4a828c9bf50034c",
                   "f2710239447e243ad069a46745270bf36629d893e8a2d7492f9497ce3d251792"),
    "repo-prune": ("90362e5e086f35a1d815aed0b3ece23be7836cb495645c5201c9ea52611ad91f",
                   "9e920878949fa9836c18c3b3e33a81b187b4986b186743c1551f46b96397e54e"),
    "repo-restore": ("57a34bf5dd65cb908d09b69e16b4353e12c4c4d86c7b811ed2297ea708b1db24",
                     "e5592365623e94ee9bef26471f20eea17d537da285c3414bb20c4deb14a9012f"),
}
SAMPLE = HERE.parent / "fixtures/v6/cross-move-content.txt"
PAYLOAD = "2548e81f4aea3e5004b03c58538a1149edf18fb3933d462449555e94a8675f6c"
FILE = "e8db02b0cd398c1048df384d063110f209f7af2a"
LIBRARY, SCOPE = "library-and-virtual-view", "scope-and-retry"
ACTIVE, FAULT = "active-library-protection", "failed-mark-is-retryable"
RESTORED, ORPHAN = "alternate-delete-restore-and-continue-writing", "missing-trash-head-remains-retryable"


def step(label, request, ret=0):
    return {"name": label, "request": request, "frozen": False, "raw": {"ret": ret}, "python": {"ret": ret}}


def profiles(backend):
    plans = {}
    for suite, (requests, expected) in SUITES.items():
        profiles = cc.frozen("v8/" + suite + ".json", requests)["profiles"]
        answers = cc.frozen("v8/" + suite + ".expected.json", expected)
        require(profiles.keys() == answers.keys(), "冻结的回收站场景不完整")
        for name, plan in profiles.items():
            require(name not in plans and plan["snapshot"] == "permissions" and plan["management"], "回收站输入不符")
            plan["suite"] = suite
            for phase in ("c_setup", *PHASES):
                items = plan.setdefault(phase, [])
                for item, ans in zip(items, answers[name].get(phase, []), strict=True):
                    require(item["name"] == ans["name"], "冻结步骤错位")
                    item.pop("go_expected", None)
                    item.update(frozen=True, raw=ans["raw"], python=ans["python"], rows=ans.get("sqlite", {}))
                    if backend == "mysql":
                        for key in ("tokens", "RepoUserToken", "peer"):
                            if key in item["rows"]:
                                item["rows"][key] = [[0]]
                    for spec in item.get("inspect", {}).values():
                        spec.setdefault("params", [])
            plans[name] = plan
    read = "get_trash_repo_owner"
    for name in (LIBRARY, RESTORED):
        files = (["trash-check/payload.txt", "handoff.txt"] if name == LIBRARY else
                 ["restore.txt", "next.txt", "C-after-restore.txt"])
        plans[name]["verify"] = [
            step("verify-" + leaf, [first.LOOKUP, "$origin", "/" + leaf], v1.ZERO if i else FILE)
            for i, leaf in enumerate(files)
        ] + [step("verify-owner", ["seafile_get_repo_owner", "$origin"], "$owner"),
             step("verify-revocation", ["check_permission", "$origin", "$reader"], None)]
    plans[ACTIVE]["after_restart"] = [step("active-owner", ["seafile_get_repo_owner", "$origin"], "$owner")]
    plans[FAULT]["after_restart"] = [
        step("retry-after-trigger-removal", [sql.PRUNE, "$missing"]),
        step("verify-retry", [read, "$missing"], None)]
    for name, repo in ((SCOPE, "$one"), (ACTIVE, "$origin"), (FAULT, "$missing"), (ORPHAN, "$orphan")):
        takeover = plans[name]["after_c_handoff"]
        takeover.append(step("C-reads-owner", [read, repo], "$owner" if name == ORPHAN else None))
        if name == ORPHAN:
            takeover.append(step("C-retries-missing-head", [sql.RESTORE, repo], -1))
        takeover.append(step("C-marks", [sql.PRUNE, repo]))
        plans[name]["verify"] = [step("verify-no-owner", [read, repo], None)]
    return plans


def seed_rows(root, db, statements, symbols):
    instructions = cc.substitute(statements, symbols)
    for stmt in instructions:
        if db is not None:
            stmt["sql"] = stmt["sql"].replace("INSERT OR REPLACE", "REPLACE")
    cc.seed_rows(root, db, {"seed": instructions})


def fault(root, db, trigger, *, remove=False):
    require(trigger["sql"].startswith("CREATE TRIGGER fail_gc_marker BEFORE INSERT ON GarbageRepos "),
            "垃圾标记触发器不符")
    stmt = "DROP TRIGGER fail_gc_marker" if remove else trigger["sql"]
    if db is None:
        cc.seed_rows(root, None, {"seed": [{"sql": stmt, "params": []}]})
    else:
        if not remove:
            stmt = ("CREATE TRIGGER fail_gc_marker BEFORE INSERT ON GarbageRepos "
                    "FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='fixture marker failure'")
        db._admin(f"USE seafile_db; {stmt};".encode())


def identify(api, server, db, programs, original):
    process = share.identify(api, server, "mysql" if db else "sqlite", db, original, programs)
    require(api.docker("inspect", "--format", "{{.Image}}", server.container_id) == programs["image"], "镜像不符")
    cc.connect(api, server)
    for name in ("first_file_probe.py", "ccnet_probe.py"):
        api.docker("cp", HERE / name, f"{server.container_id}:/tmp/{name}")
    return process


def probe(api, server, db, item, symbols):
    request = cc.substitute(item["request"], symbols)
    inspect = cc.substitute(item.get("inspect", {}), symbols)
    payload = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
    if request[0] == first.POST:
        api.docker("cp", SAMPLE, f"{server.container_id}:{v1.INPUT}")
    # 要等调度线程有机会提交统计。不要在原版 SQLite 提交时由同一探针立即抢读锁。
    scheduled = request[0] in (sql.POST, first.POST, "share_subdir_to_user")
    batch = [{"request": request, "wait_seconds": item.get("wait_seconds"), "inspect": {} if db or scheduled else inspect}]
    payload.update(queries={} if db or scheduled else first.sqlite_queries(), batch=batch, client_sha256=CLIENT_SHA256,
                   sample=PAYLOAD)
    call, = server.run(HERE / "repo_trash_probe.py", payload)
    if db is not None:
        call.update(rows=first.mysql_rows(db), inspect=cc.mysql_inspect(api, db, inspect))
    elif scheduled:
        del payload["batch"]
        payload.update(queries=first.sqlite_queries(), inspect=inspect)
        call.update(server.run(HERE / "repo_trash_probe.py", payload))
    require(call["request"] == api.digest(request), f"{item['name']} 实际请求不符")
    if alias := item.get("capture"):
        rid = json.loads(call["text"])["ret"]
        require(UUID(rid).version == 4 and str(UUID(rid)) == rid and rid not in symbols.values(), "造数库 ID 不符")
        symbols[alias] = rid
    for spec in inspect.values():
        if alias := spec.get("capture"):
            head = target(call["rows"], "Branch", spec["params"][0])[3]
            require(re.fullmatch("[0-9a-f]{40}", head) and alias not in symbols, "提交引用不符")
            symbols[alias] = head
    return request, call


def response(api, phase, item, symbols, call):
    name = item["name"]
    raw, decoded = cc.substitute([item["raw"], item["python"]], symbols)
    if "del-time" in item.get("time_fields", []):
        for obj, typed in zip(raw["ret"], decoded["ret"], strict=True):
            obj["del-time"] = typed["del_time"] = target(call["rows"], "RepoTrash", obj["repo-id"])[7]
    require(call["text"] == first.compact(raw), f"{name} 响应原文不符")
    require(api.canonical(call["typed"]) == api.canonical(decoded), f"{name} 原客户端解码不符")
    checks = cc.substitute(item.get("rows", {}), symbols)
    require(call["inspect"] == {k: api.digest(v) for k, v in checks.items()}, f"{name} 即时 SQL 断言不符")
    # 实际请求、响应及解码已经逐项核实，跨运行时只把动态库 ID、提交和秒值换回冻结占位符。
    stable = {k: ("$" + k if k in ("view", "one", "same-owner", "other-owner") else v)
              for k, v in symbols.items()}
    return {"phase": phase, "name": name, "method": item["request"][0], "frozen": item["frozen"],
            "request": api.digest(cc.substitute(item["request"], stable)),
            "raw": hashlib.sha256(first.compact(item["raw"]).encode()).hexdigest(),
            "decoded": api.digest(item["python"]), "error": raw.get("err_code")}


def poll(server, db):
    if db is not None:
        return first.mysql_rows(db)
    return server.run(HERE / "first_file_probe.py", {"requests": [], "queries": first.sqlite_queries()})["rows"]


def settled(server, db, before, expected, actual, name):
    pending = {**expected, "RepoSize": before["RepoSize"], "RepoFileCount": before["RepoFileCount"]}
    deadline = time.monotonic() + 30
    while actual != expected:
        diff = [k for k in expected if expected[k] != actual[k]]
        require(pending == actual and time.monotonic() < deadline, f"{name} 行或主键不符，涉及 {diff}")
        time.sleep(0.1)
        actual = poll(server, db)
    return expected

def object_data(root, repo, kind, oid):
    require(re.fullmatch("[0-9a-f]{40}", oid) and str(UUID(repo)) == repo, "对象路径不符")
    path = root / "seafile-data/storage" / kind / repo / oid[:2] / oid[2:]
    data = path.read_bytes()
    if kind == "fs":
        data = zlib.decompress(data)
    require(oid == (v1.commit_id(data) if kind == "commits" else v1.sha1(data)), "对象 ID 不符")
    return data


def commit(root, repo, oid):
    obj = json.loads(object_data(root, repo, "commits", oid))
    require(obj["repo_id"] == repo and obj["commit_id"] == oid and obj["second_parent_id"] is None, "提交归属不符")
    return obj


def seed_history(root, symbols, windows):
    """从锁定 v2 的初始提交重建 C 写入的目录、原始文件及块，供四次停服后逐字核对。"""
    repo = symbols["origin"]
    h = v1.History(repo)
    current = symbols.get("origin_head", symbols.get("head"))
    head = commit(root, repo, current)
    payload = SAMPLE.read_bytes()
    h.store("blocks", payload)
    require(h.store("fs", v1.fs_bytes(v1.file_object(payload))) == FILE, "文件对象不符")
    nested = "view" in symbols
    parent = commit(root, repo, head["parent_id"])
    if nested:
        original = commit(root, repo, parent["parent_id"])
        directory = json.loads(object_data(root, repo, "fs", parent["root_id"]))["dirents"][0]
        when = sql.in_window(directory["mtime"], windows["seafile_post_dir"])
        require(parent["description"] == 'Added directory "trash-check"'
                and parent["root_id"] == h.directory([{"id": v1.ZERO, "mode": 0o40000,
                                                      "mtime": when, "name": "trash-check"}]), "初始目录不符")
        sql.in_window(parent["ctime"], windows["seafile_post_dir"])
        h.store("commits", json.dumps(parent).encode())
    else:
        original = parent
    require(original["root_id"] == v1.ZERO and original["parent_id"] is None, "v2 原始父链不符")
    h.store("commits", json.dumps(original).encode())
    top, = json.loads(object_data(root, repo, "fs", head["root_id"]))["dirents"]
    file = json.loads(object_data(root, repo, "fs", top["id"]))["dirents"][0] if nested else top
    name = "payload.txt" if nested else "restore.txt"
    mtime = sql.in_window(file["mtime"], windows[first.POST])
    entry = {"id": FILE, "mode": 0o100644, "modifier": v1.OWNER, "mtime": mtime, "name": name, "size": 69}
    if nested:
        directory = h.directory([entry])
        view = commit(root, symbols["view"], symbols["view_head"])
        require(view["root_id"] == directory and view["parent_id"] is None, "虚拟库与原库子目录不符")
        entry = {"id": directory, "mode": 0o40000, "mtime": sql.in_window(top["mtime"], windows[first.POST]),
                 "name": "trash-check"}
    require(h.directory([entry]) == head["root_id"] and head["description"] == f'Added "{name}"', "原文件路径不符")
    sql.in_window(head["ctime"], windows[first.POST])
    h.store("commits", json.dumps(head).encode())
    h.entries, h.commits = [entry], [head]
    return h, h.verify(root)


def append_empty(root, h, write):
    """由已验证的父提交和调用窗口重算空文件写入的目录与提交，不信任新对象的父链。"""
    head, stamp, name, window = write
    actual = commit(root, h.repo, head)
    listing = json.loads(object_data(root, h.repo, "fs", actual["root_id"]))["dirents"]
    mtime, = [entry["mtime"] for entry in listing if entry["name"] == name]
    require(sql.in_window(mtime, window) <= sql.in_window(stamp, window), "空文件时间不符")
    h.entries.append({"id": v1.ZERO, "mode": 0o100644, "modifier": v1.OWNER,
                      "mtime": mtime, "name": name, "size": 0})
    h.entries.sort(key=lambda entry: entry["name"], reverse=True)
    obj = h.commits[-1].copy()
    obj.update(root_id=h.directory(h.entries), description=f'Added "{name}"', ctime=stamp, parent_id=h.head)
    obj["commit_id"] = v1.commit_id(json.dumps(obj).encode())
    require(obj == actual, "空文件提交、描述、父链或根目录不符")
    h.store("commits", json.dumps(obj).encode())
    h.commits.append(obj)


def setup_batch(api, root, db, programs, plan, items, setup, windows):
    symbols = plan["symbols"]
    if "seed" in items[0]:
        seed_rows(root, db, items[0]["seed"], symbols)
    after = root.parent / ("setup-" + str(len(setup["processes"])))
    after.mkdir()
    with api.CServer(root, db) as server:
        setup["processes"].append(identify(api, server, db, programs, True))
        for item in items:
            request, call = probe(api, server, db, item, symbols)
            method = request[0]
            windows[method] = call["window"]
            setup["cases"].append(response(api, "c_setup", item, symbols, call))
            rows = call["rows"]
            if method == sql.DESTROY:
                sql.in_window(target(rows, "RepoTrash", request[1])[7], call["window"])
            if method in (first.POST, "share_subdir_to_user"):
                repo = request[1] if method == first.POST else symbols["view"]
                head = target(rows, "Branch", repo)[3]
                if method == "share_subdir_to_user":
                    symbols["view_head"] = head
                deadline = time.monotonic() + 30
                while not (any(r[1:] == [repo, 69, head] for r in rows["RepoSize"])
                           and any(r[1:] == [repo, 1] for r in rows["RepoFileCount"])):
                    require(time.monotonic() < deadline, "原版造数统计未收敛")
                    time.sleep(0.1)
                    rows = poll(server, db)
        server.stop_and_export(after)
    require(sql.stopped(api, after, db)[0] == rows, "造数停服后表数据不符")
    return after


def prepare(api, base, snapshot, db, plan, programs, root):
    current = root / "input"
    shutil.copytree(base, current)
    if db is not None:
        db.restore(snapshot)
    symbols = plan["symbols"]
    if "sample" in symbols:
        require(symbols["sample"] == "fixtures/v6/cross-move-content.txt", "原版载荷路径不符")
        symbols["sample"] = v1.INPUT
    seed = plan.get("seed", [])
    seed_rows(current, db, [s for s in seed if not s["sql"].startswith("CREATE TRIGGER")], symbols)
    setup = {"processes": [], "cases": []}
    windows, batch = {}, []
    for item in plan["c_setup"]:
        if "seed" in item:
            current = setup_batch(api, current, db, programs, plan, batch, setup, windows)
            batch = []
        batch.append(item)
    if batch:
        current = setup_batch(api, current, db, programs, plan, batch, setup, windows)

    rows, other, counters = sql.stopped(api, current, db)
    history, template = None, None
    if first.POST in windows:
        history, template = seed_history(current, symbols, windows)
        if "view" in symbols:
            for rid in (history.repo, symbols["view"]):
                require(target(rows, "SharedRepo", rid)[2:] == [share.OWNER, share.READER, "r"], "原版授权缺失")
            require(target(rows, "VirtualRepo", symbols["view"])[2:] == [history.repo, "/trash-check", history.head],
                    "虚拟库基线不符")
        expected = int("view" in symbols or db is None)
        require(len(rows["RepoUserToken"]) == len(rows["RepoTokenPeerInfo"]) == expected, "造数令牌或设备不符")
    for alias in ("one", "same-owner", "other-owner"):
        if alias in symbols:
            repo = symbols[alias]
            row = target(rows, "RepoTrash", repo)
            owner = share.READER if alias == "other-owner" else share.OWNER
            obj = commit(current, repo, row[3])
            require(row[2] == obj["repo_name"] == alias and row[4] == obj["creator_name"] == owner
                    and obj["parent_id"] is None and obj["root_id"] == v1.ZERO, "原版空库造数不符")
    storage = share.data.storage(api, current)
    setup.update(storage=storage, rows_sha256=api.digest(rows), other_sha256=other)
    if db is not None:
        setup["mysql_uuid"] = db.query("SELECT @@server_uuid")
    return SimpleNamespace(root=current, snapshot=db.snapshot() if db else None, info=setup, rows=rows,
                           other=other, counters=counters, history=history, template=template)

def run_copy(api, seed, db, plan, programs, factory):
    with TemporaryDirectory(prefix="repo-trash-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db is not None:
            db.restore(seed.snapshot)
            report["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "测试与造数复用数据库")
        rows, other, counters = sql.stopped(api, current, db)
        require((rows, other, counters) == (seed.rows, seed.other, seed.counters)
                and share.data.storage(api, current) == seed.info["storage"], "未还原同一份停服快照")
        symbols, history = plan["symbols"].copy(), deepcopy(seed.history)
        triggers = [s for s in plan.get("seed", []) if s["sql"].startswith("CREATE TRIGGER")]
        if triggers:
            fault(current, db, triggers[0])
            checked, other, keys = sql.stopped(api, current, db)
            require(checked == rows and keys == counters and other != seed.other, "拒写触发器安装不符")
        report["input_sha256"] = api.digest([rows, counters, other, seed.info["storage"]])
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            frames, writes = [], []
            with make(current, db, config_append="") as server:
                report["processes"].append(identify(api, server, db, programs, original))
                require(poll(server, db) == rows, f"{phase} 重启或接管后业务行不符")
                for item in plan[phase]:
                    request, call = probe(api, server, db, item, symbols)
                    case = response(api, phase, item, symbols, call)
                    frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                                   api.digest(call["typed"])])
                    commits = {history.head: history.commits[-1]} if history else {}
                    expected = sql.update(rows, counters, request, item["raw"] == {"ret": 0},
                                          call["rows"], call["window"], commits, symbols)
                    rows = settled(server, db, rows, expected, call["rows"], item["name"])
                    if request[0] == sql.POST:
                        head = target(rows, "Branch", request[1])[3]
                        if original and request[3] != "next.txt":
                            symbols["c_head"] = head
                        writes.append((head, target(rows, "RepoInfo", request[1])[3], request[3], call["window"]))
                    case["rows"] = api.digest(sql.stable(rows, symbols))
                    report["cases"].append(case)
                server.stop_and_export(after)
            actual, schema, keys = sql.stopped(api, after, db)
            require((actual, schema, keys) == (rows, other, counters), f"{phase} 停服后行、模式或自增计数不符")
            storage = share.data.storage(api, after)
            evidence = {"storage": storage, "rows_sha256": api.digest(rows), "other_sha256": other,
                        "counters_sha256": api.digest(counters), "frames_sha256": api.digest(frames)}
            if history:
                for write in writes:
                    append_empty(after, history, write)
                history.verify(after, seed.template)
                active = any(r[1] == history.repo for r in rows["Repo"])
                require(target(rows, "Branch" if active else "RepoTrash", history.repo)[3] == history.head,
                        "分支或回收站未指向预期提交")
                evidence.update(head=history.head, parent=history.commits[-1]["parent_id"],
                                root=history.commits[-1]["root_id"], active=active, payload_sha256=PAYLOAD)
            else:
                require(storage == seed.info["storage"], "清理不应删改存储对象")
            report["phases"][phase] = evidence
            if triggers and phase == "steps":
                fault(after, db, triggers[0], remove=True)
                other = seed.other
                require(sql.stopped(api, after, db) == (rows, other, counters), "移除触发器后未恢复原表和模式")
            current = after
        return report


def compare(api, backend, plan, seed, copies):
    expected = [(phase, item["name"], item["request"][0], item["frozen"]) for phase in PHASES for item in plan[phase]]
    setup = {p["container"] for p in seed.info["processes"]}
    for copy in copies:
        actual = [(c["phase"], c["name"], c["method"], c["frozen"]) for c in copy["cases"]]
        require(expected == actual and tuple(copy["phases"]) == PHASES, "回收站阶段或请求缺失")
        require(len(copy["processes"]) == 4 and all(p["container"] not in setup for p in copy["processes"]),
                "回收站进程缺失或复用造数容器")
    return cc.compare(api, copies, {"backend": backend, "container": None})


def mysql_scripts(api, root):
    # 与首次文件写入一致，仅从 Rust 主工作树的锁定检出读取原版安装 SQL。
    listing = subprocess.check_output(["git", "worktree", "list", "--porcelain", "-z"], cwd=Path(api.__file__).parent)
    main = Path(listing.split(b"\0", 1)[0].removeprefix(b"worktree ").decode())
    folder = root / "mysql"
    folder.mkdir()
    for name in ("ccnet.sql", "seafile.sql"):
        (folder / name).write_bytes(subprocess.check_output([
            "git", "-C", main / "repos/seafile-server", "--no-replace-objects", "show",
            f"{share.REVISION}:scripts/sql/mysql/{name}"]))
    return folder


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    require(replay.file_sha256(SAMPLE) == PAYLOAD, "冻结载荷摘要不符")
    plans, programs, seeds = profiles(backend), {}, {}
    results = {name: [] for name in plans}
    with TemporaryDirectory(prefix="repo-trash-seed-") as tmp:
        root = Path(tmp)
        base = root / "v2"
        base.mkdir()
        if backend == "mysql" and sql_dir is None:
            sql_dir = mysql_scripts(replay, root)
        snapshot, source = share.data.prepare(replay, backend, base, "granted", sql_dir)
        source.update(storage=share.data.storage(replay, base), v2_manifest=share.data.MANIFEST, suites=SUITES,
                      payload_sha256=PAYLOAD)
        with cc.sandbox(replay, snapshot) as db:
            if db:
                require(replay.docker("inspect", "--format", "{{.Image}}", db.container_id) == source["mysql_image"],
                        "造数 MySQL 镜像不符")
            for name, plan in plans.items():
                seeds[name] = prepare(replay, base, snapshot, db, plan, programs, root / name)
        for factory in ([None, None] if candidate is None else [None, None, candidate]):
            with cc.sandbox(replay, snapshot) as db:
                if db:
                    require(replay.docker("inspect", "--format", "{{.Image}}", db.container_id)
                            == source["mysql_image"], "回放 MySQL 镜像不符")
                for name, plan in plans.items():
                    results[name].append(run_copy(replay, seeds[name], db, plan, programs, factory))
            if len(results[LIBRARY]) == 2:
                for name, copies in results.items():
                    compare(replay, backend, plans[name], seeds[name], copies)
        output = {}
        for name, copies in results.items():
            digest = compare(replay, backend, plans[name], seeds[name], copies)
            cases = copies[0]["cases"]
            output[name] = {
                "suite": plans[name]["suite"], "setup": seeds[name].info,
                "calls": len(cases), "writes": sum(c["method"] in WRITES for c in cases),
                "sha256": digest, "cases": cases,
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies],
            }
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": CLIENT_SHA256, "programs": programs,
                "source": source, "profiles": output, "calls": sum(p["calls"] for p in output.values()),
                "writes": sum(p["writes"] for p in output.values())}
