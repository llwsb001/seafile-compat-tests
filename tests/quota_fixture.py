"""在各自的 v2 隔离副本上用两份锁定 C 和可选候选回放 v5 配额。"""

from contextlib import closing
import hashlib
from pathlib import Path
import runpy
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
share = SimpleNamespace(**runpy.run_path(str(HERE / "share_read_fixture.py")))
inspect_mysql = runpy.run_path(str(HERE / "share_write_fixture.py"))["inspect_mysql"]
cc, data, require = share.cc, share.data, share.require
REVISION, CLIENT, PHASES = share.REVISION, share.CLIENT, share.PHASES
V5 = "c00b8ef0f7f1ee9599ce92eec9ea66487c9e7e154a4fc973b04600275a389173"
USAGE, SHARED = "seafile_get_user_quota_usage", "seafile_get_user_share_usage"
SET, GET, CHECK = "set_user_quota", "get_user_quota", "check_quota"
CONFIG = "set_server_config_string"
WRITES = {SET: "UserQuota", CONFIG: "SeafileConf"}
MAX = 2**63 - 1
MIN = -(2**63)


def case(name, request, value, error=None):
    expected = {"ret": value}
    if error:
        expected.update(err_code=error, err_msg="Internal server error")
    return {"name": name, "request": request, "expect": expected}


def extra_limits(spec, mysql):
    user, empty, rid = (spec["symbols"][key] for key in ("owner", "empty", "origin"))
    spec["steps"].extend([
        case("uppercase-usage", [USAGE, user.upper()], 150 if mysql else 0),
        case("uppercase-share-usage", [SHARED, user.upper()], 1770 if mysql else 0),
        case("uppercase-quota", [GET, user.upper()], 500 if mysql else -2),
        case("set-uppercase", [SET, user.upper(), 600], 0),
        case("read-original-spelling", [GET, user], 600 if mysql else 500),
        case("reset-owner", [SET, user, 500], 0),
        case("read-uppercase-again", [GET, user.upper()], 500 if mysql else 600),
        case("replace-same-quota", [SET, user, 500], 0),
        case("invalid-id", [CHECK, "bad", 0], -1),
        case("empty-id", [CHECK, "", 0], -1),
        case("negative-delta", [CHECK, rid, -151], 0),
        case("minimum-delta", [CHECK, rid, MIN], 0),
        case("overflowing-delta", [CHECK, rid, MAX], 0),
        case("maximum-quota", [SET, empty, MAX], 0),
        case("read-maximum", [GET, empty], MAX),
        case("minimum-quota", [SET, empty, MIN], 0),
        case("read-minimum-fallback", [GET, empty], -2),
        case("empty-email", [SET, "", 333], 0),
        case("read-empty-email", [GET, ""], 333),
    ])


def extra_defaults(spec):
    user, rid = (spec["symbols"][key] for key in ("owner", "repo"))
    steps = spec["steps"]
    steps.append(case("zero-explicit", [SET, user, 0], 0))
    for label, value, quota in (
        ("zero", "0", 0), ("negative", "-1k", -1000), ("mixed", " +2mB ", 2_000_000),
        ("invalid", "1KiB", -2), ("maximum", str(MAX), -2), ("minimum", str(MIN), -2),
        ("overflow", str(MAX + 1), -2), ("unit-only", "GB", 0), ("gigabytes", "6G", 6_000_000_000),
    ):
        steps.append(case("config-" + label, [CONFIG, "quota", "default", value], 0))
        steps.append(case("read-" + label, [GET, user], quota))
        steps.append(case("check-" + label, [CHECK, rid, 0], -1 if quota in (0, -1000) else 0))


def special_owner(symbols, mysql):
    """独立的补充副本。避免改变三份 v5 造数或原有配额归属。"""
    rid, other = symbols["origin"], symbols["shared"]
    exempt = "prefix-dtable@seafile.test"
    seed = [{"sql": "UPDATE RepoOwner SET owner_id=? WHERE repo_id=?", "params": [exempt, rid]},
            {"sql": "INSERT INTO RepoSize (repo_id,size,head_id) VALUES (?,200,'')", "params": [rid]}]
    steps = [case("exempt-usage", [USAGE, exempt], 200),
             case("exempt-limit", [SET, exempt, 1], 0),
             case("exempt-over-quota", [CHECK, rid, 1], 0),
             case("exempt-virtual", [CHECK, symbols["otherVirtual"], 1], 0)]
    # 安装 SQL 的 MySQL size 列是 BIGINT UNSIGNED，负数仅 SQLite 能表示。
    if not mysql:
        seed.append({"sql": "INSERT INTO RepoSize (repo_id,size,head_id) VALUES (?,-1,'')", "params": [other]})
        steps.extend([case("negative-usage", [USAGE, symbols["owner"]], -1, 500),
                      case("negative-share", [SHARED, symbols["owner"]], -1, 500),
                      case("regular-limit", [SET, symbols["owner"], 1], 0),
                      case("negative-refused", [CHECK, other, 0], -1)])
    return {"symbols": {"owner": exempt, "repo": rid}, "seed": seed, "steps": steps}


def handoff(spec, expected):
    user = spec["symbols"]["owner"]
    for phase in ("after_restart", "after_c_handoff"):
        spec.setdefault(phase, []).append(case(phase + "-read", [GET, user], expected))
    spec["after_c_handoff"].extend([
        case("C-continues", [SET, user, 701], 0), case("C-reads-change", [GET, user], 701),
    ])
    spec["verify"] = [case("C-restarted", [GET, user], 701)]


def profiles(backend):
    require(backend in ("sqlite", "mysql"), "未知数据库后端")
    mysql = backend == "mysql"
    plans = {}
    for name, item in cc.frozen("v5/quota.json", V5)["profiles"].items():
        require(item["snapshot"] == "permissions", "配额快照不符")
        spec = cc.substitute(item, item["symbols"])
        spec.pop("management", None)  # 旧启动器的开关不参与原版回放。
        for statement in spec.setdefault("seed", []):
            statement.setdefault("params", [])
            if mysql:
                statement["sql"] = statement["sql"].replace("INSERT OR IGNORE INTO", "INSERT IGNORE INTO")
        plans[name] = spec
    primary = plans["quota-with-shares"]
    extras = plans["special-owner"] = special_owner(primary["symbols"], mysql)
    extra_limits(primary, mysql)
    defaults = plans["missing-default-and-share-size"]
    extra_defaults(defaults)
    missing = plans["missing-shared-group"]
    missing["steps"].append(case("missing-size-limit", [SET, missing["symbols"]["owner"], 123], 0))
    for spec, limit in ((primary, 500), (defaults, 6_000_000_000), (missing, 123), (extras, 1)):
        handoff(spec, limit)
    return plans


def queries(mysql):
    key = "id" if mysql else "rowid"
    tables = {"UserQuota": "user,quota", "SeafileConf": "cfg_group,cfg_key,value,property"}
    return {table: {"sql": f"SELECT {key},{columns} FROM {table} ORDER BY {key}", "params": []}
            for table, columns in tables.items()}


def checks_for(step, tables):
    method, *args = step["request"]
    checks = {**tables, **step.get("inspect", {})}
    if method == SET and args[0] is not None:
        checks["target"] = {"sql": "SELECT user,quota FROM UserQuota WHERE user=?", "params": args[:1]}
    if method == CONFIG:
        checks["target"] = {"sql": "SELECT value,property FROM SeafileConf WHERE cfg_group=? AND cfg_key=?",
                            "params": args[:2]}
    return checks


def check_state(api, step, before, case, observed):
    method, *args = step["request"]
    changed = {key for key in before if before[key] != observed[key]}
    if method not in WRITES or case["error"] is not None:
        require(not changed, f"{step['name']} 读取或失败后改变了配额或配置")
    else:
        expected = [args] if method == SET else [[args[2], 0]]
        require(changed == {WRITES[method]} and observed["target"] == api.digest(expected),
                f"{step['name']} 写入未生效或影响其它表")
        if "quota" in observed:
            require(observed["quota"] == api.digest([[args[1]]]), "v5 大整数写入被截断")
    return {key: observed[key] for key in before}


def stopped_state(api, root, db, tables):
    """分别摘要配额和配置行，以及本次任何阶段都不应更改的其它业务行。"""
    digest = hashlib.sha256()
    if db is not None:
        watched = inspect_mysql(api, db, tables)
        excluded = tuple(f"INSERT INTO `{name}` ".encode() for name in tables)
        for line in db.snapshot().splitlines():
            if line.startswith(b"INSERT INTO ") and not line.startswith(excluded):
                digest.update(line + b"\n")
    else:
        for name, relative in data.PATHS.items():
            digest.update(relative.encode())
            with closing(sqlite3.connect((root / relative).as_uri() + "?mode=ro", uri=True)) as conn:
                excluded = ()
                if name == "seafile.db":
                    watched = {key: api.digest(conn.execute(q["sql"]).fetchall()) for key, q in tables.items()}
                    excluded = tuple(f'INSERT INTO "{key}" ' for key in tables)
                for row in conn.iterdump():
                    if row.startswith("INSERT INTO ") and not row.startswith(excluded):
                        digest.update(row.encode() + b"\n")
    return watched, digest.hexdigest(), data.storage(api, root)


def execute(api, server, db, steps, before, config_sha):
    cc.connect(api, server)
    api.docker("cp", HERE / "ccnet_probe.py", f"{server.container_id}:/tmp/ccnet_probe.py")
    tables = queries(db is not None)
    # 先读启动状态，每次写入紧随 SQL 观测，再发送下一次 RPC。
    checked = []
    for i, step in enumerate(steps):
        method, *args = step["request"]
        if method in WRITES:
            expected = {"ret": -1, "err_code": 503, "err_msg": "Bad arguments"} if args[0] is None else {"ret": 0}
            step = {**step, "expect": expected}
        if i == 0 or method in WRITES:
            step = {**step, "inspect": checks_for(step, tables)}
        checked.append(step)
    cases = []
    for batch, checks in cc.batches(checked):
        result = server.run(HERE / "quota_probe.py", {
            "pid": server.evidence["pid"], "steps": batch, "config_sha256": config_sha,
            "inspect": checks if db is None else {},
        })
        actual = [(c["name"], c["method"], c["request"]) for c in result["cases"]]
        expected = [(s["name"], s["request"][0], api.digest(s["request"])) for s in batch]
        require(actual == expected, "请求次数、顺序或参数不符")
        cases.extend(result["cases"])
        if checks:
            rows = result["inspect"] if db is None else inspect_mysql(api, db, checks)
            require(rows.keys() == checks.keys(), "缺少即时数据库检查")
            before = check_state(api, batch[-1], before, cases[-1], rows)
            cases[-1]["inspect"] = rows
    return cases, before


def expected_config(backend, append):
    base = (f"[database]\ntype={backend}\ncreate_tables=false\n"
            "[fileserver]\nhost=127.0.0.1\nport=8082\nuse_go_fileserver=false\n")
    return base + ("\n" + append + "\n" if append else "")


def run_profile(api, backend, root, db, spec, factory, programs):
    append = spec.get("config_append", "")
    config = expected_config(backend, append)
    tables = queries(db is not None)
    with TemporaryDirectory(prefix="quota-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        cc.seed_rows(current, db, spec)
        if db is not None:
            # 未排序的 GROUP BY 取决于执行计划。各副本在造数后统一刷新统计，保留原版返回顺序。
            status = db.query("ANALYZE TABLE RepoOwner, VirtualRepo, RepoSize").splitlines()
            require(len(status) == 3 and all(row.endswith("\tstatus\tOK") for row in status),
                    "MySQL 配额表统计未就绪")
        before, protected, storage = stopped_state(api, current, db, tables)
        config_sha = hashlib.sha256(config.encode()).hexdigest()
        result = {"input_sha256": api.digest([data.database(api, current, db), storage]),
                  "config_sha256": config_sha, "processes": [], "cases": []}
        if db is not None:
            result["mysql_uuid"] = db.query("SELECT @@server_uuid")
        for phase in PHASES:
            original = factory is None or phase in ("after_c_handoff", "verify")
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db, config_append=append) as server:
                require(server.evidence["config"] == config, "启动配置与冻结场景不符")
                result["processes"].append(share.identify(api, server, backend, db, original, programs))
                cases, before = execute(api, server, db, spec[phase], before, config_sha)
                result["cases"].extend({**c, "phase": phase} for c in cases)
                server.stop_and_export(after)
            require(stopped_state(api, after, db, tables) == (before, protected, storage),
                    f"{phase} 停服后配额、配置、其它业务行或对象不符")
            current = after
        return result


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == REVISION, "原版 C 提交不符")
    plans = profiles(backend)
    programs, runs = {name: {} for name in plans}, {name: [] for name in plans}
    with TemporaryDirectory(prefix="quota-frozen-") as tmp:
        root = Path(tmp)
        snapshot, source = data.prepare(api, backend, root, "granted", sql_dir)
        for factory in ([None, None] if candidate is None else [None, None, candidate]):
            with cc.sandbox(api, snapshot) as db:
                if db is not None:
                    require(api.docker("inspect", "--format", "{{.Image}}", db.container_id)
                            == source["mysql_image"], "MySQL 镜像与建表实例不一致")
                for name, spec in plans.items():
                    if db is not None:
                        db.restore(snapshot)
                    runs[name].append(run_profile(api, backend, root, db, spec, factory, programs[name]))
        for key in ("c", "candidate", "image"):
            require(len({p.get(key) for p in programs.values()}) == 1, "场景间的产物或镜像不同")
        reports = {}
        for name, copies in runs.items():
            digest = cc.compare(api, copies, {"backend": backend, "container": None})
            cases = copies[0]["cases"]
            reports[name] = {
                "cases": cases, "sha256": digest, "config_sha256": copies[0]["config_sha256"],
                "calls": len(cases), "writes": sum(c["method"] in WRITES for c in cases),
                "instances": [{k: v for k, v in r.items() if k != "cases"} for r in copies],
            }
        return {"backend": backend, "candidate_checked": candidate is not None,
                "c_revision": REVISION, "client": CLIENT, "source": source, "profiles": reports,
                "calls": sum(r["calls"] for r in reports.values()),
                "writes": sum(r["writes"] for r in reports.values())}
