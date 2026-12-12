"""在两份原版 C 和可选的第三份候选上逐步核对 v3 分享写入。"""

from contextlib import closing, contextmanager, nullcontext
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
cc = SimpleNamespace(**runpy.run_path(str(HERE / "ccnet_fixture.py")))
data = SimpleNamespace(**runpy.run_path(str(HERE / "permission_data.py")))
require = data.require
REVISION = "6b13248efe65bf743883998050197dd80839843b"
V3 = "75578677f0589074b22705fbea81b0e4c0bfa37d203dbd67fbca72667d4a32c4"
CLOUD = "[general]\ncloud_mode=true\n"
TABLES = {
    "SharedRepo": "repo_id,from_email,to_email,permission",
    "RepoGroup": "repo_id,group_id,user_name,permission",
    "InnerPubRepo": "repo_id,permission",
    "WebAP": "repo_id,access_property",
}
TARGET = {"personal": "SharedRepo", "group": "RepoGroup", "public": "InnerPubRepo",
          "public-cloud": "InnerPubRepo", "access": "WebAP"}


def profiles():
    # 旧清单仅提供输入。响应由指定提交的 C 在对应后端生成。
    doc = cc.frozen("v3/manifest.json", V3)
    require(doc["fixture"] == "v3" and doc["v2_manifest_sha256"] == data.MANIFEST, "v3 与 v2 不匹配")
    symbols = doc["symbols"]
    repo, owner = symbols["repo"], symbols["owner"]
    plans = cc.substitute(doc["scenarios"], symbols)
    # 第 3 组是 v2 中没有初始分享的独立组。保留原有父组、子组以及虚拟库的关联。
    add, remove = "seafile_group_share_repo", "seafile_remove_repo_group"
    plans["group"]["steps"][-1:-1] = [
        {"name": "bulk-invalid", "request": [remove, 0, owner]},
        {"name": "bulk-first", "request": [add, repo, 3, owner, "r"]},
        {"name": "bulk-second", "request": [add, symbols["personal"], 3, symbols["guest"], "rw"]},
        {"name": "bulk-unrelated", "request": [remove, 3, symbols["reader"]]},
        {"name": "bulk-owner", "request": [remove, 3, owner]},
        {"name": "bulk-all", "request": [remove, 3, None]},
        {"name": "bulk-repeat", "request": [remove, 3, None]},
    ]
    write = "seafile_repo_set_access_property"
    plans["access"] = {
        "watch": plans["personal"]["watch"],
        "steps": [
            {"name": "access-null-repo", "request": [write, None, "own"]},
            {"name": "access-short-id", "request": [write, "invalid", "own"]},
            {"name": "access-null", "request": [write, repo, None]},
            {"name": "access-uppercase", "request": [write, repo, "PUBLIC"]},
            {"name": "access-locked", "request": [write, repo, "own"], "lock": True},
            {"name": "access-retry", "request": [write, repo, "own"]},
            {"name": "access-public", "request": [write, repo, "public"]},
            {"name": "access-repeat", "request": [write, repo, "public"]},
            {"name": "access-reject", "request": [write, repo, "bad"]},
            {"name": "access-private", "request": [write, repo, "private"]},
        ],
        "handoff": [{"name": "C-replaces-existing-property", "request": [write, repo, "own"]}],
    }
    for name, plan in plans.items():
        plan["target"] = TARGET[name]
        plan["repo"] = repo
        plan["reads"] = [["check_permission", *pair] for pair in plan["watch"]]
        plan["reads"] += [["repo_has_been_shared", repo, flag] for flag in (0, 1)]
        if name == "access":
            plan["reads"].append(["seafile_repo_query_access_property", repo])
    return plans


@contextmanager
def mysql_lock(db, table):
    """在专属 MySQL 的独立事务中锁住整张索引及间隙，仍允许普通读。"""
    require(table in TABLES, "未知持锁表")
    args = ["docker", "exec", "-i", "-e", "MYSQL_PWD", db.container_id, "mysql", "--protocol=TCP",
            "-h127.0.0.1", "-u", db.env["SEAFILE_MYSQL_DB_USER"], "--unbuffered", "--batch",
            "--skip-column-names", "seafile_db"]
    env = {**os.environ, "MYSQL_PWD": db.env["SEAFILE_MYSQL_DB_PASSWORD"]}
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env) as proc:
        try:
            proc.stdin.write(f"START TRANSACTION; SELECT COUNT(*) FROM {table} FOR UPDATE;\n".encode())
            proc.stdin.flush()
            require(select.select([proc.stdout], [], [], 10)[0] and proc.stdout.readline().strip().isdigit(),
                    "MySQL 未确认取得写锁")
            yield
        finally:
            try:
                proc.communicate(b"ROLLBACK;\n", timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
            require(proc.returncode == 0, "MySQL 持锁事务未正常结束")


def queries(plan, mysql):
    key = "id" if mysql else "rowid"
    result = {table: {"sql": f"SELECT {key},{fields} FROM {table} ORDER BY {key}", "params": []}
              for table, fields in TABLES.items()}
    table = plan["target"]
    result["target"] = {"sql": f"SELECT {TABLES[table]} FROM {table} WHERE repo_id=? ORDER BY {key}",
                        "params": [plan["repo"]]}
    return result


def inspect_mysql(api, db, checks):
    # 同一个连接批量读回主键和每个业务列。HEX(JSON_ARRAY(...)) 区分 NULL、字符串和数值。
    sql = []
    for name, query in checks.items():
        fields, rest = cc.mysql_sql(query)[7:].split(" FROM ", 1)
        sql.append(f"SELECT '{name}',HEX(JSON_ARRAY({fields})) FROM {rest}")
    rows = {key: [] for key in checks}
    for line in db.query(";".join(sql)).splitlines():
        name, encoded = line.split("\t")
        rows[name].append(json.loads(bytes.fromhex(encoded)))
    return {name: api.digest(items) for name, items in rows.items()}


def stopped_state(api, root, db, checks):
    """核对停服后的四张表，另外对两库中其余业务行及存储对象取摘要。"""
    other = hashlib.sha256()
    if db is not None:
        excluded = tuple(f"INSERT INTO `{name}` ".encode() for name in TABLES)
        for line in db.snapshot().splitlines():
            if line.startswith(b"INSERT INTO ") and not line.startswith(excluded):
                other.update(line + b"\n")
        rows = inspect_mysql(api, db, checks)
    else:
        for relative in sorted(data.PATHS.values()):
            other.update(relative.encode())
            with closing(sqlite3.connect((root / relative).as_uri() + "?mode=ro", uri=True)) as conn:
                if relative == data.PATHS["seafile.db"]:
                    rows = {name: api.digest(conn.execute(q["sql"], q["params"]).fetchall())
                            for name, q in checks.items()}
                excluded = tuple(f'INSERT INTO "{name}" ' for name in TABLES)
                for statement in conn.iterdump():
                    if statement.startswith("INSERT INTO ") and not statement.startswith(excluded):
                        other.update(statement.encode() + b"\n")
    return rows, other.hexdigest(), data.storage(api, root)


def probe(api, server, requests, checks, lock=False):
    report = server.run(HERE / "share_write_probe.py", {
        "pid": server.evidence["pid"], "requests": requests, "inspect": checks, "lock": lock,
    })
    calls = report["calls"]
    require([row["request"] for row in calls] == [api.digest(r) for r in requests],
            "调用次数或请求次序不符")
    require(set(report["inspect"]) == set(checks), "缺少即时 SQL 检查")
    return calls, report["inspect"]


def observe(api, server, db, plan, step, checks):
    case = {"name": step["name"]}
    if "request" in step:
        lock = step.get("lock", False)
        with mysql_lock(db, plan["target"]) if lock and db is not None else nullcontext():
            calls, rows = probe(api, server, [step["request"]], checks if db is None else {},
                                lock=lock and db is None)
            case.update(calls[0])
            if db is not None:
                rows = inspect_mysql(api, db, checks)
        reads, _ = probe(api, server, plan["reads"], {})
    else:
        reads, rows = probe(api, server, plan["reads"], checks if db is None else {})
        if db is not None:
            rows = inspect_mysql(api, db, checks)
    require(all(row["error"] is None for row in reads), f"{case['name']} 观察请求失败")
    return {**case, "inspect": rows, "reads": reads}


def check_step(api, plan, before, case):
    """核实锁失败、撤销、重启、接管，同时校验第 87 项是否与分享行相符。"""
    name, target = case["name"], plan["target"]
    rows = case["inspect"]
    require(all(before["inspect"][t] == rows[t] for t in TABLES if t != target),
            f"{name} 改动了其它分享表")
    values = [row["ret"] for row in case["reads"]]
    shared = rows["target"] != api.digest([])
    flags = [int(shared and target == "SharedRepo"), int(shared and target in ("SharedRepo", "RepoGroup"))]
    require(values[3:5] == flags, f"{name} 的 repo_has_been_shared 与分享行不符")
    if target == "WebAP":
        access = values[-1]
        expected = [] if access is None else [[plan["repo"], access]]
        require(rows["target"] == api.digest(expected), f"{name} 的 WebAP 和回读不一致")
    if "method" not in case:
        require(rows == before["inspect"] and case["reads"] == before["reads"],
                f"{name} 改变了分享状态或有效权限")
    elif case["ret"] == -1 or case["error"] is not None:
        require(rows == before["inspect"] and case["reads"] == before["reads"],
                f"{name} 失败后状态发生变化")
    if name.startswith("C-"):
        require(case["ret"] == 0 and rows[target] != before["inspect"][target],
                f"{name} 原版接管写入未生效")


def check_profile(api, backend, name, plan, cases):
    by_name = {item["name"]: item for item in cases}
    for i, step in enumerate(plan["steps"]):
        if step.get("lock"):
            retry = plan["steps"][i + 1]
            failed, after = by_name[step["name"]], by_name[retry["name"]]
            require(step["request"] == retry["request"] and failed["ret"] == -1 and after["ret"] == 0
                    and after["inspect"]["target"] != failed["inspect"]["target"], "未观察到持锁失败和重试成功")

    def permissions(label):
        return [row["ret"] for row in by_name[label]["reads"][:3]]

    def same(first, second):
        return by_name[first]["inspect"] == by_name[second]["inspect"]

    if name == "personal":
        require(permissions("retry-add-with-uppercase") == ["r", None, "r"]
                and same("retry-add-with-uppercase", "duplicate-keeps-permission")
                and permissions("remove-with-uppercase")[0] == ("rw" if backend == "sqlite" else None)
                and permissions("remove-with-lowercase")[0] is None
                and permissions("remove-preexisting-share")[2] is None
                and permissions("C-modifies-existing-personal-share")[0] == "rw"
                and permissions("verify")[0] is None, "个人分享、大小写或撤销结果不符")
    elif name == "group":
        require(permissions("group-retry-add-to-ancestor") == ["r", "r", None]
                and same("group-retry-add-to-ancestor", "group-duplicate")
                and permissions("group-update-permission") == ["rw", "rw", None]
                and permissions("group-remove-ancestor-falls-back") == ["r", "r", None]
                and permissions("group-remove-child-denies") == [None] * 3
                and permissions("C-updates-existing-group-share") == ["rw", "rw", None]
                and permissions("verify") == [None] * 3, "祖先群组授权或撤销不符")
        require(by_name["bulk-invalid"]["error"] is not None and same("bulk-second", "bulk-unrelated")
                and not same("bulk-first", "bulk-second") and not same("bulk-unrelated", "bulk-owner")
                and by_name["bulk-owner"]["inspect"]["target"] == api.digest([])
                and not same("bulk-owner", "bulk-all") and same("bulk-all", "initial")
                and same("bulk-all", "bulk-repeat"), "按分享者或整组删除不符")
    elif name == "access":
        for label, value in (("access-retry", "own"), ("access-public", "public"),
                             ("access-reject", "public"), ("takeover", "private"), ("verify", "own")):
            require(by_name[label]["reads"][-1]["ret"] == value, f"{label} 回读属性不符")
        require(same("access-public", "access-repeat") and by_name["access-reject"]["error"] is not None,
                "属性重复写入或拒绝无效值的状态不符")
    else:
        cloud = name == "public-cloud"
        require(permissions("public-replace")[0] == (None if cloud else "rw")
                and permissions("public-does-not-override-personal") == [None, None if cloud else "rw", "r"]
                and by_name["public-null"]["inspect"]["target"] == api.digest([[plan["repo"], None]])
                and same("public-remove-null-row", "initial") and same("public-repeat-remove", "initial")
                and permissions("C-replaces-existing-public-permission")[0] == (None if cloud else "rw")
                and same("verify", "initial"), "内部公开、SQL NULL 或撤销结果不符")


def check_identity(ev, backend, cloud, original, use_c):
    require(ev["backend"] == backend and "use_go_fileserver=false" in ev["config"]
            and (CLOUD in ev["config"]) == bool(cloud)
            and ev["client"] == "/opt/c-src/python/seafile/rpcclient.py", "客户端、后端或云模式不符")
    if use_c:
        require(ev["revision"] == REVISION, "C 提交不符")
    if original is not None:
        require(all(ev[k] == original[k] for k in ("config", "image", "client")), "运行环境不符")
        require((ev["sha256"] == original["sha256"]) == use_c, "服务端身份不符")


def run_profile(api, root, db, backend, name, plan, original, candidate):
    checks = queries(plan, db is not None)
    cloud = CLOUD if plan.get("cloud") else ""
    initial, protected, storage = stopped_state(api, root, db, checks)
    source = data.database(api, root, db)
    phases = (
        ("initial", plan["steps"]), ("restart", []), ("takeover", plan["handoff"]), ("verify", []),
    )
    with TemporaryDirectory(prefix="share-steps-") as tmp:
        cases, processes = [], []
        current = root
        for index, (phase, steps) in enumerate(phases):
            use_c = candidate is None or index >= 2
            factory = api.CServer if use_c else candidate
            dest = Path(tmp) / phase
            dest.mkdir()
            with factory(current, db, config_append=cloud) as server:
                ev = server.evidence
                check_identity(ev, backend, cloud, original, use_c)
                if original is None:
                    original = ev
                network = "none" if db is None else "container:" + db.container_id
                require(ev["container"] == server.container_id and
                        api.docker("inspect", "--format", "{{.HostConfig.NetworkMode}}", server.container_id)
                        == network, "实例或隔离数据库不符")
                processes.append({k: ev[k] for k in ("container", "pid", "sha256")})
                cc.connect(api, server)
                api.docker("cp", HERE / "ccnet_probe.py", f"{server.container_id}:/tmp/ccnet_probe.py")
                for step in [{"name": phase}, *steps]:
                    case = observe(api, server, db, plan, step, checks)
                    if cases:
                        check_step(api, plan, cases[-1], case)
                    else:
                        require(case["inspect"] == initial, "启动后分享表发生变化")
                    cases.append(case)
                server.stop_and_export(dest)
            require(stopped_state(api, dest, db, checks) == (cases[-1]["inspect"], protected, storage),
                    f"{name} {phase} 停服后的分享表、其它业务数据或对象不符")
            current = dest
    require(processes[0]["sha256"] == processes[1]["sha256"], "重启使用了不同产物")
    check_profile(api, backend, name, plan, cases)
    return original, {
        "cases": cases, "processes": processes, "input_sha256": api.digest([source, storage]),
        **({"mysql_uuid": db.query("SELECT @@server_uuid")} if db is not None else {}),
    }


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == REVISION and backend in ("sqlite", "mysql"), "基线提交或后端不符")
    plans = profiles()
    with TemporaryDirectory(prefix="share-frozen-") as tmp:
        root = Path(tmp)
        snapshot, source = data.prepare(api, backend, root, "granted", sql_dir)
        copies = [None, None] if candidate is None else [None, None, candidate]
        baseline, reports = {}, {name: [] for name in plans}
        for factory in copies:
            with cc.sandbox(api, snapshot) as db:
                if db is not None:
                    require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) ==
                            source["mysql_image"], "MySQL 镜像与建表实例不同")
                    db._admin(b"SET GLOBAL innodb_lock_wait_timeout=1")
                for name, plan in plans.items():
                    if db is not None:
                        db.restore(snapshot)
                    ev, report = run_profile(api, root, db, backend, name, plan, baseline.get(name), factory)
                    baseline.setdefault(name, ev)
                    reports[name].append(report)
        require(len({ev["sha256"] for ev in baseline.values()}) == 1, "场景间的 C 产物不一致")
        if candidate is not None:
            require(len({runs[-1]["processes"][0]["sha256"] for runs in reports.values()}) == 1,
                    "场景间的候选产物不一致")
        result = {}
        for name, runs in reports.items():
            digest = cc.compare(api, runs, {"backend": backend, "container": None})
            cases = runs[0]["cases"]
            writes = sum("method" in case for case in cases)
            result[name] = {
                "cases": cases, "sha256": digest, "writes": writes,
                "calls": writes + sum(len(case["reads"]) for case in cases),
                "instances": [{k: v for k, v in item.items() if k != "cases"} for item in runs],
            }
        return {
            "backend": backend, "candidate_checked": candidate is not None, "c_revision": REVISION,
            "client": baseline["personal"]["client"], "profiles": result, "source": source,
            "writes": sum(r["writes"] for r in result.values()), "calls": sum(r["calls"] for r in result.values()),
        }
