"""以冻结 v8 提交图对照历史保留、库状态、重启和原版接管。"""

from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import runpy
import shutil
import sqlite3
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
share = SimpleNamespace(**runpy.run_path(str(HERE / "share_read_fixture.py")))
commit_id = runpy.run_path(str(HERE / "verify_fixtures.py"))["commit_id"]
cc, require, PHASES = share.cc, share.require, share.PHASES
REQUESTS = "fea819b8bf942cf00ccc43faa93f7a50ff923e1336c70469c15973bb1c340b00"
EXPECTED = "66d4ca52fb8fa14a8c356737401a667f345fddc1a13f17d4924d0dbecbd65a05"
ARCHIVE = "b52993b520c269da1b407cd724a5c758e8998ced3e7fcd6d7523a1595722f0ff"
CLIENT_SHA256 = "a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52"
CLEAN, STATUS = "clean_up_repo_history", "set_repo_status"
LIMIT, SINCE = "set_repo_history_limit", "set_repo_valid_since"
WRITES = {CLEAN, STATUS, LIMIT, SINCE}
TABLES = {
    "RepoHistoryLimit": "repo_id,days",
    "RepoValidSince": "repo_id,timestamp",
    "RepoInfo": "repo_id,name,update_time,version,is_encrypted,last_modifier,status,type",
    "Repo": "repo_id", "Branch": "repo_id,name,commit_id", "RepoHead": "repo_id,branch_name",
    "VirtualRepo": "repo_id,origin_repo,path,base_commit",
}
# 各组在被测进程重启时可见的历史，应与对应的冻结读取逐字段相同。
PERSISTED = {
    "merge-and-limits": "full-history-after-clearing-cutoff",
    "cleanup-and-handoff": "persisted-cutoff-after-restart",
    "configured-default": "explicit-full-history-overrides-global",
    "legacy-null-cutoff": "null-sql-timestamp-is-head-only",
    "sqlite-write-errors": "failed-writes-preserve-visible-history",
}
HEAD_TIME = {"08ab7800-bf37-4f6f-8b6f-fbca20800001": 1700000030,
             "08ab7800-bf37-4f6f-8b6f-fbca20800002": 1700000022}


def step(name, request, ret=0, error=None):
    raw = {"ret": ret} if not error else {"ret": -1, "err_code": 503, "err_msg": error}
    return {"name": name, "request": request, "raw": raw,
            "python": {"error": error} if error else raw, "frozen": False}


def status_steps(origin, absent):
    # v8 的两个库没有 RepoInfo。另用 v2 原库和它的四个虚拟库核对 UPDATE 传播。
    root, docs = share.ORIGIN, share.DOCS
    return [
        step("null-limit-id", [LIMIT, None, 0], error="Invalid repo id"),
        step("orphan-cutoff", [SINCE, absent, 2147483649]),
        step("second-null-id", [SINCE, None, 6]),
        step("invalid-status-id", [STATUS, "invalid", 1], error="Arguments error"),
        step("null-status-id", [STATUS, None, 1], error="Arguments error"),
        step("negative-status", [STATUS, root, -1], error="Arguments error"),
        step("unknown-status", [STATUS, root, 2], error="Arguments error"),
        step("absent-status-update", [STATUS, absent, 1]),
        step("absent-status-default", ["get_repo_status", absent]),
        step("no-info-status-update", [STATUS, origin, 1]),
        step("no-info-status-default", ["get_repo_status", origin]),
        step("origin-read-only", [STATUS, root, 1]),
        step("virtual-inherits-read-only", ["get_repo_status", docs], 1),
        step("virtual-row-only", [STATUS, docs, 0]),
        step("origin-shadows-virtual-row", ["get_repo_status", docs], 1),
        step("origin-still-read-only", ["get_repo_status", root], 1),
        step("origin-resynchronizes-virtual-rows", [STATUS, root, 1]),
        step("repeat-origin-status", [STATUS, root, 1]),
    ]


def profiles():
    plans = cc.frozen("v8/history-retention.json", REQUESTS)["profiles"]
    answers = cc.frozen("v8/history-retention.expected.json", EXPECTED)
    require(plans.keys() == answers.keys() == PERSISTED.keys(), "冻结场景缺失")
    reads = {}
    for name, plan in plans.items():
        symbols = plan["symbols"]
        require(plan["snapshot"] == "permissions" and plan["management"]
                and plan["archive"] == {"path": "history-retention-commits.tar.gz", "sha256": ARCHIVE}
                and [symbols["origin"], symbols["virtual"]] == list(HEAD_TIME), "v8 造数与归档不符")
        plan["seed"] = cc.substitute(plan["seed"], symbols)
        for phase in PHASES:
            items = []
            for req, ans in zip(plan.get(phase, []), answers[name].get(phase, []), strict=True):
                require(req["name"] == ans["name"], "冻结请求与响应次序不符")
                item = {"name": req["name"], "request": cc.substitute(req["request"], symbols),
                        "raw": ans["raw"], "python": ans["python"], "frozen": True}
                items.append(item)
                if item["request"][0] == "seafile_get_commit_list":
                    reads[item["name"]] = item
            plan[phase] = items

    for name, plan in plans.items():
        origin, virtual, absent = (plan["symbols"][key] for key in ("origin", "virtual", "absent"))
        status = int(name == "merge-and-limits")
        if status:
            plan["steps"].extend(status_steps(origin, absent))
        if name == "cleanup-and-handoff":
            plan["steps"].extend([
                step("null-cleanup-id", [CLEAN, None, 0], error="Invalid arguments"),
                step("virtual-cleanup-head", [CLEAN, virtual, 0]),
                step("virtual-cleanup-clock", [CLEAN, virtual, 1]),
                step("virtual-cleanup-keeps-newer-clock", [CLEAN, virtual, 0]),
            ])
        if name == "sqlite-write-errors":
            plan["steps"].append(step("status-write-fails", [STATUS, share.ORIGIN, 1], -1))
        for phase in PHASES[1:]:
            verify = phase == "verify"
            listing = reads["global-head-only-applies" if verify else PERSISTED[name]]
            watch = [
                step(phase + "-limit", ["get_repo_history_limit", origin], 0 if verify else -1),
                step(phase + "-status", ["get_repo_status", share.ORIGIN], 1 - status if verify else status),
                step(phase + "-virtual", ["get_repo_status", share.DOCS], 1 - status if verify else status),
            ]
            if not plan[phase]:
                watch.append({**listing, "name": phase + "-history", "frozen": False})
            plan[phase][:0] = watch
        takeover = plan["after_c_handoff"]
        if name != "cleanup-and-handoff":
            takeover.append(step("C-clears-cutoff", [SINCE, origin, -1]))
        takeover.extend([
            step("C-advances-to-head", [CLEAN, origin, 0]),
            step("C-keeps-head-only", [LIMIT, origin, 0]),
            step("C-toggles-status", [STATUS, share.ORIGIN, 1 - status]),
        ])
    return plans


def install_history(api, root):
    path = HERE.parent / "fixtures/v8/history-retention-commits.tar.gz"
    require(api.file_sha256(path) == ARCHIVE, "v8 提交归档摘要不符")
    with tarfile.open(path) as archive:
        require(len(archive.getmembers()) == 7, "v8 历史对象不完整")
        for member in archive:
            require(member.isfile(), "v8 只接受提交文件")
            data = archive.extractfile(member).read()
            obj = json.loads(data)
            repo, oid = obj["repo_id"], obj["commit_id"]
            require(repo in HEAD_TIME and oid == commit_id(data)
                    and member.name == f"data/storage/commits/{repo}/{oid[:2]}/{oid[2:]}", "v8 提交 ID 不符")
            dest = root / "seafile-data" / member.name.removeprefix("data/")
            dest.parent.mkdir(parents=True, exist_ok=True)
            with dest.open("xb") as output:
                output.write(data)


def faults(root, db, triggers, *, remove=False):
    """只在停服后装卸拒写触发器。原版接管前先恢复相同的业务表及模式。"""
    ops = {"policy": "INSERT ON RepoHistoryLimit", "cutoff": "INSERT ON RepoValidSince",
           "status": "UPDATE ON RepoInfo"}
    names = ["fixture_reject_history_" + key for key in ops]
    require([t["sql"].split()[2] for t in triggers] == names[:2], "冻结触发器不符")
    if remove:
        sql = ["DROP TRIGGER " + name for name in names]
    elif db is None:
        sql = [t["sql"] for t in triggers] + [
            "CREATE TRIGGER fixture_reject_history_status BEFORE UPDATE OF status ON RepoInfo "
            "BEGIN SELECT RAISE(ABORT, 'fixture status write failure'); END"]
    else:
        sql = [f"CREATE TRIGGER {name} BEFORE {op} FOR EACH ROW "
               "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='fixture'"
               for name, op in zip(names, ops.values())]
    if db is not None:
        db._admin(("USE seafile_db;\n" + ";\n".join(sql) + ";").encode())
    else:
        uri = (root / share.data.PATHS["seafile.db"]).as_uri() + "?mode=rw"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            for stmt in sql:
                conn.execute(stmt)
            conn.commit()


def sqlite_queries():
    return {name: f"SELECT rowid,{fields} FROM {name} ORDER BY rowid" for name, fields in TABLES.items()}


def mysql_rows(db):
    selects = [f"SELECT '{name}',HEX(JSON_ARRAY(id,{fields})) FROM {name} ORDER BY id"
               for name, fields in TABLES.items()]
    rows = {name: [] for name in TABLES}
    sql = "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY;" + ";".join(selects) + ";COMMIT"
    for line in db.query(sql).splitlines():
        name, encoded = line.split("\t")
        rows[name].append(json.loads(bytes.fromhex(encoded)))
    return rows


def stopped(api, root, db):
    """核对所有业务数据和模式。只排除另行核对的行及 REPLACE 推进的两个自增计数。"""
    if db is None:
        other = {}
        for name, path in share.data.PATHS.items():
            with closing(sqlite3.connect((root / path).as_uri() + "?mode=ro", uri=True)) as conn:
                exclude = ()
                if name == "seafile.db":
                    rows = {table: [list(r) for r in conn.execute(sql)] for table, sql in sqlite_queries().items()}
                    exclude = tuple(f'INSERT INTO "{t}" ' for t in TABLES)
                other[name] = api.digest([line for line in conn.iterdump() if not line.startswith(exclude)])
        return rows, api.digest(other)
    rows, other, table = mysql_rows(db), [], None
    for line in db.snapshot().splitlines():
        if line.startswith(b"CREATE TABLE `"):
            table = line.split(b"`")[1].decode()
        if table in rows and line.startswith(f"INSERT INTO `{table}` ".encode()):
            continue
        if line.startswith(b") ENGINE=") and table in ("RepoValidSince", "RepoHistoryLimit"):
            counter = re.search(rb" AUTO_INCREMENT=(\d+)", line)
            require((int(counter[1]) if counter else 1) == (rows[table][-1][0] + 1 if rows[table] else 1),
                    f"{table} 自增计数不符")
            if counter:
                line = line.replace(counter[0], b"")
        other.append(line)
    return rows, hashlib.sha256(b"\n".join(other)).hexdigest()


def update(before, item, observed, window, clocks):
    """由上一步推导整表，只有正天数清理写入的 Unix 秒取自实测。"""
    if item["request"][0] not in WRITES or item["raw"] != {"ret": 0}:
        return before
    method, repo, value = item["request"]
    rows = deepcopy(before)
    if method == STATUS:
        targets = {repo} | {r[1] for r in rows["VirtualRepo"] if r[2] == repo}
        for row in rows["RepoInfo"]:
            if row[1] in targets:
                row[7] = value
        return rows
    if method == LIMIT and any(row[1] == repo for row in rows["VirtualRepo"]):
        return before
    table = "RepoHistoryLimit" if method == LIMIT else "RepoValidSince"
    entries = rows[table]
    if method == CLEAN:
        old = next((r[2] or 0 for r in entries if r[1] == repo), -1)
        if value <= 0:
            value = HEAD_TIME[repo]
        else:
            begin, end = window
            require(type(begin) is int and type(end) is int and 0 < begin <= end, "清理时间窗无效")
            if old >= end - 86400 * value:
                return before
            require(old < begin - 86400 * value, "时间窗口跨越已有截止点")
            actual, = [r[2] for r in observed[table] if r[1] == repo]
            require(type(actual) is int and begin <= actual + 86400 * value <= end, "清理时间不在调用窗口内")
            value = actual
        if value <= old:
            return before
    # SQLite rowid 和 MySQL id 都由 REPLACE 重新分配。NULL 键可重复插入。
    key = entries[-1][0] + 1 if entries else 1
    rows[table] = [row for row in entries if repo is None or row[1] != repo] + [[key, repo, value]]
    if method == CLEAN and item["request"][2] > 0:
        clocks[key] = {"name": item["name"], "window": window, "timestamp": value}
    return rows


def normalized(api, rows, clocks):
    stable = deepcopy(rows)
    for row in stable["RepoValidSince"]:
        if row[0] in clocks:
            capture = clocks[row[0]]
            require(row[2] == capture["timestamp"], "已验证的清理时间被改写")
            row[2] = capture["name"]
    return api.digest(stable)


def record(api, item, call, phase, before, clocks):
    name, request = item["name"], item["request"]
    require(call["request"] == api.digest(request), f"{name} 实际请求不符")
    raw = json.dumps(item["raw"], ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    require(call["text"] == raw, f"{name} 原始响应不符")
    require(api.canonical(call["typed"]) == api.canonical(item["python"]), f"{name} 原版解码不符")
    rows = update(before, item, call["rows"], call["window"], clocks)
    require(api.canonical(call["rows"]) == api.canonical(rows), f"{name} 数据库内容或主键不符")
    case = {"phase": phase, "name": name, "method": request[0], "request": call["request"],
            "raw": hashlib.sha256(call["text"].encode()).hexdigest(), "decoded": api.digest(call["typed"]),
            "error": item["raw"].get("err_code"), "rows": normalized(api, rows, clocks), "frozen": item["frozen"]}
    return case, rows


def execute(api, server, db, phase, steps, report, rows):
    cc.connect(api, server)
    for name in ("ccnet_probe.py", "first_file_probe.py"):
        api.docker("cp", HERE / name, f"{server.container_id}:/tmp/{name}")
    payload = {key: server.evidence[key] for key in ("pid", "binary", "sha256", "config")}
    payload.update(client_sha256=CLIENT_SHA256, queries=sqlite_queries() if db is None else {})
    # SQLite 由容器内探针逐次查表。MySQL 每次返回后由宿主查询专用沙箱，再发下一次请求。
    for batch in ([steps] if db is None else [[item] for item in steps]):
        payload["requests"] = [item["request"] for item in batch]
        calls = server.run(HERE / "retention_probe.py", payload)
        require(len(calls) == len(batch), "调用次数不符")
        for item, call in zip(batch, calls):
            if db is not None:
                call["rows"] = mysql_rows(db)
            case, rows = record(api, item, call, phase, rows, report["clocks"])
            report["cases"].append(case)
    return rows


def run_profile(api, backend, seed, db, plan, factory, programs):
    with TemporaryDirectory(prefix="retention-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        require(share.data.storage(api, current) == seed.storage, "起始对象与种子不符")
        if db is not None:
            db.restore(seed.snapshot)
        triggers = [s for s in plan["seed"] if s["sql"].startswith("CREATE TRIGGER")]
        cc.seed_rows(current, db, {"seed": [s for s in plan["seed"] if s not in triggers]})
        rows, original_schema = stopped(api, current, db)
        require(sum(r[2] == share.ORIGIN for r in rows["VirtualRepo"]) == 4
                and not rows["RepoHistoryLimit"], "v2 虚拟库或初始策略不符")
        other = original_schema
        if triggers:
            faults(current, db, triggers)
            checked, other = stopped(api, current, db)
            require(checked == rows and original_schema != other, "故障注入前后数据或触发器异常")
        report = {"cases": [], "processes": [], "phases": {}, "clocks": {},
                  "input_sha256": api.digest([rows, other, seed.storage])}
        if db is not None:
            report["mysql_uuid"] = db.query("SELECT @@server_uuid")
        config = plan.get("config_append", "")
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db, config_append=config) as server:
                process = share.identify(api, server, backend, db, original, programs)
                require(api.docker("inspect", "--format", "{{.Image}}", server.container_id) == programs["image"],
                        "服务镜像不符")
                actual = programs["config"]
                require(actual.endswith("\n" + config + "\n") if config else "[history]" not in actual,
                        "历史保留配置不符")
                report["processes"].append(process)
                rows = execute(api, server, db, phase, plan[phase], report, rows)
                server.stop_and_export(after)
            require(stopped(api, after, db) == (rows, other), f"{phase} 停服后数据或模式发生变化")
            require(share.data.storage(api, after) == seed.storage, f"{phase} 提交或其他存储对象发生变化")
            report["phases"][phase] = {"rows_sha256": api.digest(rows), "other_sha256": other,
                                       "storage": seed.storage}
            if phase == "after_restart" and triggers:
                faults(after, db, triggers, remove=True)
                other = original_schema
                require(stopped(api, after, db) == (rows, other), "移除拒写触发器后未恢复原有模式和数据")
            current = after
        return report


def compare(api, backend, plan, copies):
    expected = [(phase, item["name"], item["request"][0], api.digest(item["request"]), item["frozen"])
                for phase in PHASES for item in plan[phase]]
    for copy in copies:
        require(len(copy["processes"]) == len(PHASES) and tuple(copy["phases"]) == PHASES,
                "进程或交接阶段缺失")
        actual = [(c["phase"], c["name"], c["method"], c["request"], c["frozen"]) for c in copy["cases"]]
        require(actual == expected, "历史回放步骤缺失或次序不符")
    return cc.compare(api, copies, {"backend": backend, "container": None})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "原版或数据库后端不符")
    plans = profiles()
    results = {name: [] for name in plans}
    programs = {name: {} for name in plans}
    with TemporaryDirectory(prefix="retention-seed-") as tmp:
        root = Path(tmp)
        snapshot, source = share.data.prepare(replay, backend, root, "granted", sql_dir)
        install_history(replay, root)
        storage = share.data.storage(replay, root)
        source.update(storage=storage, v2_manifest=share.data.MANIFEST, archive_sha256=ARCHIVE,
                      requests_sha256=REQUESTS, expected_sha256=EXPECTED)
        seed = SimpleNamespace(root=root, snapshot=snapshot, storage=storage)
        for index, factory in enumerate([None, None] if candidate is None else [None, None, candidate]):
            with cc.sandbox(replay, snapshot) as db:
                if db is not None:
                    require(replay.docker("inspect", "--format", "{{.Image}}", db.container_id)
                            == source["mysql_image"], "MySQL 与造数镜像不符")
                for name, plan in plans.items():
                    results[name].append(run_profile(replay, backend, seed, db, plan, factory, programs[name]))
            if index == 1 and candidate is not None:
                # 五组 C 自比全部通过后才允许第三份候选接管。
                for name, copies in results.items():
                    compare(replay, backend, plans[name], copies)
        output = {}
        for name, copies in results.items():
            digest = compare(replay, backend, plans[name], copies)
            cases = copies[0]["cases"]
            output[name] = {
                "calls": len(cases), "writes": sum(c["method"] in WRITES for c in cases),
                "sha256": digest, "cases": cases, "config": programs[name]["config"],
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies],
            }
        common = {k: v for k, v in programs["merge-and-limits"].items() if k != "config"}
        require(all(all(p[key] == val for key, val in common.items()) for p in programs.values()),
                "不同历史场景的服务产物或镜像不符")
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": CLIENT_SHA256, "programs": common,
                "source": source, "profiles": output,
                "calls": sum(p["calls"] for p in output.values()),
                "writes": sum(p["writes"] for p in output.values())}
