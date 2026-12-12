"""锁定 v5 基础回读和身份交接。两份 C 和可选候选从同一停服快照分开运行。"""

from contextlib import closing
import hashlib
from pathlib import Path
import runpy
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
tokens = SimpleNamespace(**runpy.run_path(str(HERE / "sync_token_fixture.py")))
inspect_mysql = runpy.run_path(str(HERE / "share_write_fixture.py"))["inspect_mysql"]
share, data, cc, require = tokens.share, tokens.data, tokens.cc, tokens.require
REVISION, PHASES = share.REVISION, share.PHASES
V5 = {
    "baseline": ("0cba549e2e11c124f18eecd93f5ac964c525d7b09a454a36e54b8d7c2c77cbf1",
                 "6a6573a0f26914931a24e6994b4687ecbbaafe53b4c67ed8dfef135d8928d40a"),
    "handoff": ("c7893f244beb93e65652a591b696c1f6a6f80287d96076f80cecc4d41054678d",
                "f4414080ea702eaf07455569257ffba377bec345237ded121e4bc49cfc04fd9f"),
}
LAYOUT = {"baseline": (0, 2, 1, 1, 1), "handoff": (4, 9, 3, 5, 4)}
WRITES = {
    "add_emailuser": "EmailUser", "seafile_add_share": "SharedRepo",
    "set_share_permission": "SharedRepo", "seafile_remove_share": "SharedRepo",
    "set_user_quota": "UserQuota", "update_role_emailuser": "UserRole", tokens.ISSUE: tokens.USERS,
}
TABLES = {"EmailUser", "SharedRepo", "UserQuota", "UserRole", tokens.USERS, tokens.DEVICES}


def profiles():
    result = {}
    for suite, (requests, responses) in V5.items():
        items = cc.frozen(f"v5/{suite}.json", requests)["profiles"]
        expected = cc.frozen(f"v5/{suite}.expected.json", responses)
        require(len(items) == 1 and items.keys() == expected.keys(), "冻结场景不符")
        name, item = next(iter(items.items()))
        require(item["snapshot"] == "permissions", "需使用 v2 权限快照")
        plan = {}
        for phase in ("c_setup", *PHASES[:3]):
            plan[phase] = []
            for step, reply in zip(item.get(phase, []), expected[name].get(phase, []), strict=True):
                require(step["name"] == reply["name"], "冻结步骤顺序不符")
                plan[phase].append({**cc.substitute(step, item["symbols"]), "expected": reply})
        # 接管时已撤销分享。原版再次启动只回读，不能重放撤销。
        plan["verify"] = [{**step, "name": "restart-" + step["name"]}
                          for step in plan["after_c_handoff"] if step["request"][0] not in WRITES]
        require(tuple(map(len, plan.values())) == LAYOUT[suite], "缺少造数、重启或接管步骤")
        result[suite] = plan
    return result


def queries(mysql):
    """覆盖四张可写表的主键和业务列。账号的随机盐及微秒仅在本次运行内核对。"""
    key = "id" if mysql else "rowid"
    protected = "SHA2(passwd,256)" if mysql else "passwd"
    department = ",is_department_owner" if mysql else ""
    checks = {}
    for table, fields in (
        ("EmailUser", "email,is_staff,is_active,reference_id" + department),
        ("UserRole", "email,role,is_manual_set"),
        ("SharedRepo", "repo_id,from_email,to_email,permission"),
        ("UserQuota", "user,quota"),
    ):
        checks[table] = {"sql": f"SELECT {key},{fields} FROM {table} ORDER BY {key}", "params": []}
        if table in ("EmailUser", "UserRole"):
            checks[table]["database"] = "usermgr.db"
    checks["private"] = {"database": "usermgr.db", "params": [],
                         "sql": f"SELECT id,ctime,{protected} FROM EmailUser ORDER BY id"}
    return checks


def targets(step):
    method, *args = step["request"]
    checks = step.get("inspect", {}).copy()
    expected = step["expected"].get("sqlite", {}).copy()
    if change := share.write_check(step["request"]):
        checks["changed"], expected["changed"] = change
    elif method == "set_user_quota":
        checks["changed"] = {"sql": "SELECT user,quota FROM UserQuota WHERE user=?", "params": args[:1]}
        expected["changed"] = [args]
    elif method == "update_role_emailuser":
        checks["changed"] = {"database": "usermgr.db", "params": args[:1],
                             "sql": "SELECT email,role,is_manual_set FROM UserRole WHERE email=?"}
        expected["changed"] = [[*args, 0]]
    elif method == "add_emailuser":
        checks["changed"] = {
            "database": "usermgr.db", "params": args[:1],
            "sql": "SELECT email,is_staff,is_active,reference_id,LENGTH(passwd),SUBSTR(passwd,1,19),"
                   "CASE WHEN ctime>0 THEN 1 ELSE 0 END FROM EmailUser WHERE email=?",
        }
        expected["changed"] = [[args[0], *args[2:], None, 148, "PBKDF2SHA256$10000$", 1]]
    return checks, expected


def mysql_checks(api, db, checks):
    # 批量读回时明确限定 ccnet 表，避免在 seafile_db 中查询同名表。
    bound = {key: {**q, "sql": q["sql"].replace(" FROM ", " FROM ccnet_db.", 1)} if cc.schema(q) else q
             for key, q in checks.items()}
    return inspect_mysql(api, db, bound)


def state(api, observed, rows, aliases):
    normalized = tokens.normalized_rows(rows, aliases)
    return {**observed, **{key: api.digest(values) for key, values in normalized.items()}}


def stopped_state(api, root, db, aliases):
    """停服导出后独立取证。令牌逐行归一，其余未涉及的业务表必须始终不变。"""
    checks = queries(db is not None)
    other = hashlib.sha256()
    if db is not None:
        observed = mysql_checks(api, db, checks)
        rows = tokens.mysql_rows(db)
        excluded = tuple(f"INSERT INTO `{table}` ".encode() for table in TABLES)
        for line in db.snapshot().splitlines():
            if line.startswith(b"INSERT INTO ") and not line.startswith(excluded):
                other.update(line + b"\n")
    else:
        observed = {}
        rows = tokens.probe.sqlite_rows(root / data.PATHS["seafile.db"])
        excluded = tuple(f'INSERT INTO "{table}" ' for table in TABLES)
        for name, relative in data.PATHS.items():
            other.update(relative.encode())
            with closing(sqlite3.connect((root / relative).as_uri() + "?mode=ro", uri=True)) as conn:
                for key, query in checks.items():
                    if query.get("database", "seafile.db") == name:
                        observed[key] = api.digest(conn.execute(query["sql"]).fetchall())
                if name == "usermgr.db":
                    # C 添加本地账号时 SQLite 也会推进该表的自增序号。
                    seq = conn.execute("SELECT name,seq FROM sqlite_sequence").fetchall()
                    last = conn.execute("SELECT MAX(id) FROM EmailUser").fetchone()[0]
                    require(seq == [("EmailUser", last)], "账号自增序号不符")
                for line in conn.iterdump():
                    if name == "usermgr.db" and line.startswith('INSERT INTO "sqlite_sequence" '):
                        continue
                    if line.startswith("INSERT INTO ") and not line.startswith(excluded):
                        other.update(line.encode() + b"\n")
    return state(api, observed, rows, aliases), other.hexdigest(), data.storage(api, root)


def check_step(api, step, case, before, after, aliases, expected):
    name, request, reply = step["name"], step["request"], step["expected"]
    method = request[0]
    require(case["method"] == method and case["request"] == api.digest(request), f"{name} 实际请求不符")
    require(case["json"] == api.digest(reply["raw"]) and case["decoded"] == api.digest(reply["python"]),
            f"{name} 原始响应或解码与冻结结果不符")
    for key, values in expected.items():
        require(after[key] == api.digest(values), f"{name} 的 {key} 未落库")
    changed = {key for key in before if before[key] != after[key]}
    allowed = {WRITES[method]} if method in WRITES else set()
    if method == "add_emailuser":
        allowed.add("private")
    require(changed == allowed, f"{name} 写入未生效或改变了其它表")
    if method == tokens.ISSUE:
        require(case["tokens"] == [step["capture"]] and step["capture"] in aliases.values(),
                f"{name} 签发引用不符")
    elif method in (tokens.BY_USER, tokens.BY_REPO):
        require(case["tokens"] == [row["token"][1:] for row in reply["raw"]["ret"]], f"{name} 列表引用不符")


def execute(api, server, db, steps, aliases, before, config_sha):
    cc.connect(api, server)
    for script in ("ccnet_probe.py", "sync_token_probe.py"):
        api.docker("cp", HERE / script, f"{server.container_id}:/tmp/{script}")
    cases = []
    for step in steps:
        name = step["name"]
        extra, expected = targets(step)
        checks = {**queries(db is not None), **extra}
        result = server.run(HERE / "identity_handoff_probe.py", {
            "pid": server.evidence["pid"], "config_sha256": config_sha, "aliases": aliases,
            "step": {k: step[k] for k in ("request", "capture") if k in step},
            "sqlite": db is None, "inspect": checks if db is None else {},
        })
        case, issued = result["case"], result["issued"]
        require((issued is not None) == ("capture" in step), f"{name} 签发次数不符")
        if issued is not None:
            require(issued not in aliases and step["capture"] not in aliases.values(), f"{name} 重复签发")
            aliases[issued] = step["capture"]
        if db is None:
            observed, rows = result["inspect"], result["rows"]
        else:
            observed, rows = mysql_checks(api, db, checks), tokens.mysql_rows(db)
        require(observed.keys() == checks.keys(), f"{name} 缺少数据库证据")
        after = state(api, observed, rows, aliases)
        if issued is not None:
            # 按实际签发调用构造期望的主键、库及用户，避免列表与 SQL 一起串库。
            normalized = tokens.normalized_rows(rows, aliases)[tokens.USERS]
            require(len(normalized) == len(aliases)
                    and normalized[-1] == [len(aliases), step["capture"], *step["request"][1:]]
                    and api.digest(normalized[:-1]) == before[tokens.USERS], f"{name} 令牌写入或关联不符")
        check_step(api, step, case, before, after, aliases, expected)
        cases.append({"name": name, **case, "inspect": {k: v for k, v in after.items() if k != "private"}})
        before = {key: after[key] for key in before}
    return cases, before


def restore(api, db, source, snapshot):
    if db is None:
        return {}
    require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == source["mysql_image"],
            "MySQL 镜像不同")
    db.restore(snapshot)
    uuid = db.query("SELECT @@server_uuid")
    require(uuid and db.container_id, "MySQL 实例标识缺失")
    return {"mysql_container": db.container_id, "mysql_uuid": uuid}


def phase_run(api, backend, db, phase, steps, current, after, previous, aliases, factory, programs):
    """只有首次运行及首次重启允许候选。其余阶段由锁定原版完成。"""
    original = factory is None or phase not in PHASES[:2]
    make = api.CServer if original else factory
    before, other, storage = previous
    config = (f"[database]\ntype={backend}\ncreate_tables=false\n"
              "[fileserver]\nhost=127.0.0.1\nport=8082\nuse_go_fileserver=false\n")
    config_sha = hashlib.sha256(config.encode()).hexdigest()
    after.mkdir()
    with make(current, db, config_append="") as server:
        ev = server.evidence
        require(ev["config"] == config and type(ev["pid"]) is int and ev["pid"] > 0, "启动配置或 PID 不符")
        process = share.identify(api, server, backend, db, original, programs)
        require(api.docker("inspect", "--format", "{{.Image}}", server.container_id) == ev["image"],
                "实际服务镜像不符")
        cases, next_state = execute(api, server, db, steps, aliases, before, config_sha)
        require([case["name"] for case in cases] == [s["name"] for s in steps] and steps, "阶段步骤缺失")
        server.stop_and_export(after)
    stopped = stopped_state(api, after, db, aliases)
    require(stopped == (next_state, other, storage), f"{phase} 导出后数据库或存储对象不符")
    process.update(phase=phase, binary=ev["binary"], socket=ev["socket"], config_sha256=config_sha,
                   backend=backend, image=ev["image"], client=ev["client"], other_sha256=other,
                   database_before=api.digest(before), database_after=api.digest(next_state),
                   storage_sha256=storage["sha256"], calls=len(cases))
    if db is not None:
        process.update(mysql_container=db.container_id, mysql_uuid=db.query("SELECT @@server_uuid"))
    return process, [{**case, "phase": phase} for case in cases], stopped


def run_copy(api, backend, root, snapshot, source, spec, seed, initial, factory, programs, issued):
    with TemporaryDirectory(prefix="identity-copy-") as tmp, cc.sandbox(api, snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        instance = restore(api, db, source, snapshot)
        aliases = seed.copy()
        previous = stopped_state(api, current, db, aliases)
        require(previous == initial, "起始业务行或对象与停服快照不同")
        instance.update(input_sha256=api.digest([data.database(api, current, db), previous[2]]),
                        processes=[], cases=[])
        for phase in PHASES:
            after = Path(tmp) / phase
            process, cases, previous = phase_run(api, backend, db, phase, spec[phase], current, after,
                                                  previous, aliases, factory, programs)
            if db is not None:
                require(process["mysql_uuid"] == instance["mysql_uuid"]
                        and process["mysql_container"] == instance["mysql_container"], "阶段间数据库实例不同")
            instance["processes"].append(process)
            instance["cases"].extend(cases)
            current = after
        fresh = aliases.keys() - seed.keys()
        expected = {step["capture"] for step in spec["steps"] if "capture" in step}
        require({aliases[key] for key in fresh} == expected and not fresh.intersection(issued),
                "候选阶段缺少签发或副本间复用")
        issued.update(fresh)
        return instance


def run_profile(api, backend, root, snapshot, source, spec, candidate, programs):
    seed, setup, setup_cases = {}, {}, []
    if spec["c_setup"]:
        with cc.sandbox(api, snapshot) as db:
            setup = restore(api, db, source, snapshot)
            before = stopped_state(api, root, db, seed)
            require(all(before[0][key] == api.digest([]) for key in tokens.probe.TABLES), "初始令牌表不为空")
            after = root.parent / "c_setup"
            process, setup_cases, initial = phase_run(api, backend, db, "c_setup", spec["c_setup"],
                                                      root, after, before, seed, None, programs)
            require(list(seed.values()) == ["first_token"], "原版造数未签发首条令牌")
            setup.update(process=process)
            root = after
            if db is not None:
                snapshot = db.snapshot()
    else:
        with cc.sandbox(api, snapshot) as db:
            restore(api, db, source, snapshot)
            initial = stopped_state(api, root, db, seed)

    issued = set(seed)
    factories = [None, None] if candidate is None else [None, None, candidate]
    copies = [run_copy(api, backend, root, snapshot, source, spec, seed, initial, factory, programs, issued)
              for factory in factories]
    cc.compare(api, copies, {"backend": backend, "container": setup.get("process", {}).get("container")})
    if backend == "mysql":
        for key in ("mysql_container", "mysql_uuid"):
            identities = [r[key] for r in copies]
            require(len(set(identities)) == len(identities) and setup.get(key) not in identities, "MySQL 实例重复")
    cases = setup_cases + copies[0]["cases"]
    require([(c["phase"], c["method"]) for c in cases] ==
            [(phase, step["request"][0]) for phase, steps in spec.items() for step in steps],
            "造数、重启或接管的方法次序不符")
    return {
        "sha256": api.digest(cases), "cases": cases, "calls": len(cases),
        "frozen_calls": len(cases) - len(spec["verify"]), "setup": setup,
        "writes": sum(c["method"] in WRITES for c in cases),
        "instances": [{k: v for k, v in r.items() if k != "cases"} for r in copies],
    }


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == REVISION and backend in ("sqlite", "mysql"), "原版提交或后端不符")
    plans, programs = profiles(), {}
    with TemporaryDirectory(prefix="identity-handoff-") as tmp:
        root = Path(tmp) / "v2"
        root.mkdir()
        snapshot, source = data.prepare(api, backend, root, "granted", sql_dir)
        reports = {name: run_profile(api, backend, root, snapshot, source, plan, candidate, programs)
                   for name, plan in plans.items()}
        return {
            "backend": backend, "candidate_checked": candidate is not None, "c_revision": REVISION,
            "client": share.CLIENT, "source": source, "programs": programs, "profiles": reports,
            "storage": data.storage(api, root), "calls": sum(r["calls"] for r in reports.values()),
            "frozen_calls": sum(r["frozen_calls"] for r in reports.values()),
        }
