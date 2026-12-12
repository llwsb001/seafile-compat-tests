"""隔离六种启动状态，先对照两份同端 C，再从同一输入运行候选及原版接管。"""

from contextlib import contextmanager
from copy import deepcopy
import hashlib
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
rpc = SimpleNamespace(**runpy.run_path(str(HERE / "library_template_rpc.py")))
model, fx, sql, require = rpc.model, rpc.fx, rpc.sql, rpc.require
share, cc, PHASES = fx.share, fx.cc, fx.PHASES
FIRST, RESTART, HANDOFF, VERIFY = PHASES
VALID, MISSING, DANGLING = "valid", "missing", "dangling"
REJECT, CREATE, ABSENT = "reject-mapping", "create-tables", "no-table"
PROFILES = (VALID, MISSING, DANGLING, REJECT, CREATE, ABSENT)
DANGLING_ID = "b95bb53f-fe08-469f-b060-50cc4ca4bbd1"
# 独立的表清单。缺表时仍校验其余全部业务行、模式和自增值。
without = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_fixture.py")))
without.first.TABLES.pop("SystemInfo")


def creates(name, phase):
    return name == ABSENT or (name != VALID and phase == FIRST) or (name == REJECT and phase == RESTART)


def template(name):
    return name in (VALID, MISSING, REJECT)


def steps(name, phase):
    expanded = name in (MISSING, REJECT)
    count = len(model.VALID) if expanded and creates(name, phase) else 0
    return list(rpc.plan(phase, expanded, count, name == ABSENT and phase in (HANDOFF, VERIFY)))


def change(root, db, statement):
    if db:
        db._admin(("USE seafile_db; " + statement).encode())
    else:
        cc.seed_rows(root, db, {"seed": [{"sql": statement, "params": []}]})


@contextmanager
def grant_create(db, enabled):
    if not db or not enabled:
        yield
        return
    # C 同时初始化 ccnet 与 seafile。只在此副本、此阶段给沙箱账号临时建表权限。
    def privileges(action, preposition):
        return "".join(f"{action} CREATE ON {schema}_db.* {preposition} 'seafile'@'%';"
                       for schema in ("ccnet", "seafile")).encode()
    previous = db.query("SHOW GRANTS")
    try:
        db._admin(privileges("GRANT", "TO"))
        yield
    finally:
        db._admin(privileges("REVOKE", "FROM"))
        require(db.query("SHOW GRANTS") == previous, "未恢复 MySQL 沙箱权限")


def prepare(api, root, db, name):
    rows, original, counters = sql.stopped(api, root, db)
    require(rows["SystemInfo"] == [[1, model.KEY, model.ORIGINAL]], "v2 默认映射不符")
    if name in (MISSING, REJECT):
        change(root, db, "DELETE FROM SystemInfo")
    if name == DANGLING:
        require(not any(row[1] == DANGLING_ID for row in rows["Repo"]), "悬空 ID 实际存在")
        change(root, db, f"UPDATE SystemInfo SET info_value='{DANGLING_ID}'")
    if name not in (CREATE, ABSENT):
        change(root, db, "INSERT INTO SystemInfo (info_key,info_value) VALUES ('fixture_keep','untouched')")
        sql.insert(rows, counters, "SystemInfo", "fixture_keep", "untouched")
    if name == REJECT:
        body = ("FOR EACH ROW SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='fixture reject'" if db else
                "BEGIN SELECT RAISE(ABORT,'fixture reject'); END")
        change(root, db, "CREATE TRIGGER reject_mapping BEFORE INSERT ON SystemInfo " + body)
    if name in (CREATE, ABSENT):
        change(root, db, "DROP TABLE SystemInfo")
        initial = without.sql.stopped(api, root, db)
        if name == ABSENT:
            return initial, initial, original
        # 对照 C 启动时的 DDL。MySQL 的主键为 BIGINT，安装脚本中的 INT 不可替代。
        key = "id BIGINT NOT NULL PRIMARY KEY AUTO_INCREMENT, " if db else ""
        change(root, db, f"CREATE TABLE SystemInfo( {key}info_key VARCHAR(256), info_value VARCHAR(1024))")
        expected = sql.stopped(api, root, db)
        change(root, db, "DROP TABLE SystemInfo")
        require(without.sql.stopped(api, root, db) == initial, "建表对照改变起始副本")
        return initial, expected, original
    initial = sql.stopped(api, root, db)
    require(any(row[1:] == ["fixture_keep", "untouched"] for row in initial[0]["SystemInfo"]), "保留键缺失")
    require(initial[2] == counters and (initial[1] != original) == (name == REJECT), "映射造数改变模式或自增值")
    return initial, initial, original


def wait_rows(server, db, backend_fx, count, files, *, repo=None, mapped=False):
    deadline = time.monotonic() + 30
    while True:
        rows = backend_fx.poll(server, db)
        require(len(rows["Repo"]) <= count, "重复建库")
        if len(rows["Repo"]) == count:
            rid = repo or rows["Repo"][-1][1]
            branch = [row[3] for row in rows["Branch"] if row[1] == rid]
            published = all(any(row[1] == rid for row in rows[table]) for table in ("RepoInfo", "RepoOwner", "RepoHead"))
            assigned = not mapped or any(row[1:] == [model.KEY, rid] for row in rows["SystemInfo"])
            if branch and published and assigned:
                if not files or (any(r[1:] == [rid, files] for r in rows["RepoFileCount"])
                                 and any(r[1] == rid and r[3] == branch[0] for r in rows["RepoSize"])):
                    return rows
        if time.monotonic() >= deadline:
            raise TimeoutError("默认库或统计未完成")
        time.sleep(0.1)


def check_rows(actual, expected, phase):
    diff = [key for key in expected if actual.get(key) != expected[key]]
    require(actual == expected, f"{phase} 业务行、统计或主键不符，涉及 {diff}")


def identity(api, server, db, programs, original, create):
    # 每组只改变一个布尔开关，同端始终约束同一配置、镜像与二进制。
    expected = programs.get("config")
    profile = programs.copy()
    if create and expected:
        profile["config"] = expected.replace("create_tables=false", "create_tables=true")
    process = fx.identify(api, server, db, profile, original)
    require(f"create_tables={str(create).lower()}\n" in profile["config"], "建表配置不符")
    if create:
        profile["config"] = profile["config"].replace("create_tables=true", "create_tables=false")
    programs.update(profile)
    return {**process, "create_tables": create}


def run_copy(api, seed, name, db, programs, candidate):
    with TemporaryDirectory(prefix="template-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        if db:
            db.restore(seed.snapshot)
        initial, state, original = prepare(api, current, db, name)
        rows, schema, counters = deepcopy(state)
        template_tar = seed.archive if template(name) else None
        backend_fx = without if name == ABSENT else fx
        require(share.data.storage(api, current) == seed.storage, "起始对象不符")
        report = {"processes": [], "cases": [], "phases": {},
                  "input_sha256": api.digest([initial, seed.storage, name, model.data.SHA256 if template_tar else None])}
        if db:
            report["mysql_uuid"] = db.query("SELECT @@server_uuid")
        h = None
        if name == VALID:
            h = model.History(model.ORIGINAL)
            h.initial(sql.target(rows, "RepoInfo", h.repo)[3])
            h.verify(current)
            require(h.head == sql.target(rows, "Branch", h.repo)[3], "原始默认库提交不符")
        for phase in PHASES:
            original_server = candidate is None or phase in (HANDOFF, VERIFY)
            make = api.CServer if original_server else candidate
            creating, create_tables = creates(name, phase), name == CREATE
            importing = creating and template(name)
            mapped = name != ABSENT and not (name == REJECT and phase == FIRST)
            new_count = len(rows["Repo"]) + int(creating)
            after = Path(tmp) / phase
            after.mkdir()
            start = int(time.time())
            with grant_create(db, create_tables), make(current, db, create_tables=create_tables,
                                                       template_tar=template_tar) as server:
                process = identity(api, server, db, programs, original_server, create_tables)
                report["processes"].append(process)
                probe = HERE / "library_template_probe.py"
                items = server.run(probe, {})
                order = model.order_of(items, template(name))
                live = wait_rows(server, db, backend_fx, new_count, len(model.FILES) if importing else 0,
                                 repo=None if creating else h.repo, mapped=mapped)
                new = live["Repo"][-1][1] if creating else None
                # 禁止建表且缺表时每次启动都会另建一个库。C 仍要读写候选重启时留下的那个库。
                keep = name == ABSENT and phase in (HANDOFF, VERIFY)
                rid = new if creating and not keep else h.repo
                symbols = {"repo": rid, "new": new, "head": sql.target(live, "Branch", rid)[3]}
                calls, frames = rpc.execute(api, server, steps(name, phase), symbols)
                window = [start, calls["mapping"]["window"][0]]
                if phase == HANDOFF:
                    final = wait_rows(server, db, backend_fx, new_count, len(h.entries) + 1, repo=rid)
                else:
                    final = live
                require(server.run(probe, {"finish": True}) == items, "模板内容或目录顺序被修改")
                server.stop_and_export(after)

            # 导出后才读对象，原进程此时已停止。未涉及的历史、孤立库和 v2 快照逐文件保留。
            changed = set()
            if creating:
                fresh = model.History(new)
                fresh.recover(after, sql.target(live, "Branch", new)[3], order if importing else [], window)
                fresh.publish(rows, counters, mapped=mapped)
                changed.add(new)
                if keep:
                    fresh.verify(after)
                else:
                    h = fresh
            check_rows(live, rows, phase)
            mapping = sql.target(rows, "SystemInfo", model.KEY)[2] if mapped else None
            require(not mapped or mapping == h.repo, "映射与读写的库不一致")
            cases = []
            updates = rpc.readback(api, cases, phase, calls, h, mapping, order if importing else [], window)
            if phase == HANDOFF:
                head = sql.target(final, "Branch", rid)[3]
                h.recover(after, head, [model.HANDOFF], calls["write"]["window"])
                h.stats(rows, counters)
                changed.add(h.repo)
                updates.append(rpc.written(api, cases, calls, h))
            check_rows(final, rows, phase)
            h.verify(after)
            require(model.manifest(api, current, changed) == model.manifest(api, after, changed),
                    f"{phase} 原库或历史对象改变")
            exported, other, keys = backend_fx.sql.stopped(api, after, db)
            check_rows(exported, rows, phase)
            require((schema, counters) == (other, keys), f"{phase} 模式、其它表或自增值不符")
            head = h.commits[-1]
            report["cases"].extend({**case, "phase": phase} for case in cases)
            report["phases"][phase] = {
                "repo": h.repo, "mapping": mapping, "created": new, "head": h.head, "root": head["root_id"],
                "parent": head["parent_id"], "ctime": head["ctime"], "updates": updates, "order": order,
                "size": h.size, "file_count": len(h.entries),
                "size_head": sql.target(rows, "RepoSize", rid)[3] if h.entries else None,
                "rows_sha256": api.digest(rows), "counters_sha256": api.digest(keys), "other_sha256": other,
                "frames_sha256": frames, "storage": share.data.storage(api, after),
            }
            if name == REJECT and phase == FIRST:
                change(after, db, "DROP TRIGGER reject_mapping")
                schema = original
                require(sql.stopped(api, after, db) == (rows, schema, counters), "撤销拒写改变了其它状态")
            current = after
        return report


def compare(api, backend, name, copies):
    expected = [(phase, request[0]) for phase in PHASES for _, request in steps(name, phase)]
    generated = []
    for copy in copies:
        require(len(copy["processes"]) == len(PHASES) and tuple(copy["phases"]) == PHASES and
                [(c["phase"], c["method"]) for c in copy["cases"]] == expected, "缺少回放步骤、交接或重启")
        for phase, item in copy["phases"].items():
            require(bool(item["created"]) == creates(name, phase), "意外建库或漏建")
            if item["created"]:
                generated.append(item["created"])
        first, restart, handoff, verify = copy["phases"].values()
        require(restart["head"] == handoff["parent"] and handoff["head"] == verify["head"]
                and restart["repo"] == handoff["repo"] == verify["repo"], "C 未接续候选的库或父链")
        if name != ABSENT:
            require(handoff["storage"] == verify["storage"], "原版重启改写对象")
            if name != REJECT:
                require(first["storage"] == restart["storage"], "候选重启改写对象")
    require(len(set(generated)) == len(generated), "不同实例复用生成的 UUID")
    return cc.compare(api, copies, {"backend": backend, "container": None})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    archive = model.data.archive()
    require(hashlib.sha256(archive).hexdigest() == model.data.SHA256, "输入模板摘要不符")
    programs, results = {}, {name: [] for name in PROFILES}
    with TemporaryDirectory(prefix="template-seed-") as tmp:
        root = Path(tmp)
        base = root / "v2"
        base.mkdir()
        if backend == "mysql" and sql_dir is None:
            sql_dir = fx.mysql_scripts(replay, root)
        snapshot, source = share.data.prepare(replay, backend, base, "granted", sql_dir)
        storage = share.data.storage(replay, base)
        database = hashlib.sha256(snapshot).hexdigest() if snapshot else share.data.database(replay, base, None)
        source.update(storage=storage, v2_manifest=share.data.MANIFEST, template_sha256=model.data.SHA256,
                      database_sha256=database)
        seed = SimpleNamespace(root=base, snapshot=snapshot, storage=storage, archive=archive)
        for factory in ([None, None, candidate] if candidate is not None else [None, None]):
            with cc.sandbox(replay, snapshot) as db:
                if db:
                    require(replay.docker("inspect", "--format", "{{.Image}}", db.container_id)
                            == source["mysql_image"], "MySQL 镜像与造数不符")
                for name, copies in results.items():
                    copies.append(run_copy(replay, seed, name, db, programs, factory))
                    if len(copies) >= 2:
                        compare(replay, backend, name, copies)
    profiles = {}
    for name, copies in results.items():
        cases = copies[0]["cases"]
        profiles[name] = {"calls": len(cases), "writes": sum(c["method"] == sql.POST for c in cases),
                          "sha256": replay.digest(cases), "cases": cases,
                          "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
    return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
            "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
            "source": source, "profiles": profiles, "calls": sum(p["calls"] for p in profiles.values()),
            "writes": sum(p["writes"] for p in profiles.values())}
