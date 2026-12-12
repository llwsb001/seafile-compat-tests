"""沿用 v2 请求和 v5 账号步骤，预期由同后端的锁定 C 新生成。"""

from contextlib import closing, nullcontext
import hashlib
import json
from pathlib import Path
import secrets
import sqlite3
from tempfile import TemporaryDirectory
from uuid import UUID

HERE = Path(__file__).resolve().parent
V2 = "40da21f680bb649ebed1da1b51b58ea3169ce941d0d705818a0f42a3a64e0126"
V5 = "8752418117bb1257aa8c350da1ad1192b14e55ee79125a0c92f32c88d0f0c994"
ACCOUNTS = set("""
    add_emailuser remove_emailuser validate_emailuser get_emailuser get_emailuser_with_import
    get_emailuser_by_id get_emailusers search_emailusers count_emailusers count_inactive_emailusers
    update_emailuser update_role_emailuser get_superusers get_emailusers_in_list update_emailuser_id
""".split())
PATHS = {
    "seafile.db": "seafile-data/seafile.db",
    "usermgr.db": "ccnet/PeerMgr/usermgr.db",
    "groupmgr.db": "ccnet/GroupMgr/groupmgr.db",
}


def require(valid, message):
    if not valid:
        raise ValueError(message)


def frozen(name, digest):
    data = (HERE.parent / "fixtures" / name).read_bytes()
    require(hashlib.sha256(data).hexdigest() == digest, "冻结请求摘要不符")
    return json.loads(data)


def substitute(value, symbols):
    if isinstance(value, str) and value.startswith("$"):
        return symbols[value[1:]]
    if isinstance(value, list):
        return [substitute(x, symbols) for x in value]
    if isinstance(value, dict):
        return {k: substitute(v, symbols) for k, v in value.items()}
    return value


def identity_cases(ids, full):
    cases = frozen("v2/expected/identity.json", V2)
    require(len(cases) == 37, "身份场景缺失")
    result = []
    for case in cases:
        method, *args = case["request"]
        if not full and method not in ACCOUNTS:
            continue
        if method in ("get_group", "get_group_members", "is_group_user", "get_org_by_id", "org_user_exists"):
            table = ids["orgs" if "org" in method else "groups"]
            index = int(args[0])
            if 1 <= index <= len(table):
                actual = table[index - 1]
                args[0] = str(actual) if isinstance(args[0], str) else actual
        result.append({"name": case["name"], "request": [method, *args]})
    return result


def account_profile(ids, login_repo, partial_repo):
    for rid in (login_repo, partial_repo):
        require(str(UUID(rid)) == rid, "测试库 ID 无效")
    require(login_repo != partial_repo, "冲突用例不能复用改名库")
    item = frozen("v5/accounts.json", V5)["profiles"]["local-account-lifecycle"]
    profile = substitute(item, {**item["symbols"], "login_repo": login_repo})
    group = profile["seed"][-1]
    require(group["database"] == "groupmgr.db" and "VALUES (2,?,0)" in group["sql"], "群组种子发生变化")
    group["sql"] = group["sql"].replace("VALUES (2,?,0)", "VALUES (?,?,0)")
    group["params"].insert(0, ids["groups"][1])
    profile["seed"].append({
        "sql": "UPDATE RepoOwner SET owner_id='reader@example.test' WHERE repo_id=?", "params": [partial_repo],
    })
    return profile


def mysql_sql(stmt):
    """SQL 模板来自已校验的场景。字符串参数编码为十六进制，不拼接原文。"""
    parts = stmt["sql"].split("?")
    require(len(parts) == len(stmt["params"]) + 1, "SQL 参数个数不符")
    sql = parts[0]
    for value, part in zip(stmt["params"], parts[1:]):
        if type(value) is int:
            sql += str(value)
        else:
            # 用字符串字面量，让比较采用原安装表的列排序规则。
            sql += "_utf8mb4 X'" + value.encode().hex() + "'"
        sql += part
    return sql


def schema(stmt):
    database = stmt.get("database", "seafile.db")
    require(database in PATHS, "未知数据库")
    return "" if database == "seafile.db" else "USE ccnet_db;"


def seed_rows(root, db, profile):
    for statement in profile["seed"]:
        if db is not None:
            db.query(schema(statement) + mysql_sql(statement))
        else:
            path = root / PATHS[statement.get("database", "seafile.db")]
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as conn:
                conn.execute(statement["sql"], statement["params"])
                conn.commit()


def mysql_inspect(api, db, queries):
    result = {}
    for name, statement in queries.items():
        sql = mysql_sql(statement)
        require(sql.startswith("SELECT "), "写回检查只接受 SELECT")
        fields, rest = sql[7:].split(" FROM ", 1)
        data = db.query(schema(statement) + f"SELECT HEX(JSON_ARRAY({fields})) FROM {rest}")
        result[name] = api.digest([json.loads(bytes.fromhex(line)) for line in data.splitlines()])
    return result


def extra_reads():
    for index, request in enumerate((
        ["get_superusers"], ["get_emailuser_by_id", 0], ["get_emailuser_by_id", 99999],
        ["get_emailusers", "DB", -1, -1, None], ["get_emailusers", "LDAP", 0, 10, ""],
        ["get_emailusers", "DB", 0, 0, ""], ["get_emailusers", "DB", 0, 10, "unknown"],
        ["get_emailusers_in_list", "DB", "bad"], ["get_emailusers_in_list", "DB", "[]"],
        ["get_emailusers_in_list", "DB", json.dumps(["missing"] * 21)],
        ["get_emailusers_in_list", "DB", json.dumps(["member@example.test"] * 20)],
        ["get_emailusers_in_list", "DB", None], ["get_emailusers_in_list", "DB", "{}"],
        ["get_emailusers_in_list", "LDAP", "[]"], ["count_emailusers", "LDAP"],
        ["count_inactive_emailusers", "LDAP"], ["search_emailusers", "DB", "READER", -1, -1],
        ["get_emailuser_with_import", None], ["validate_emailuser", None, "!"],
        ["add_emailuser", None, "!", 0, 0], ["remove_emailuser", "DB", None],
        ["update_emailuser_id", None, "missing@example.test"],
    )):
        yield {"name": f"extra-{index}", "request": request}


def partial_writes(rid):
    reader, member = "reader@example.test", "member@example.test"
    return [
        {"name": "set-member-role", "request": ["update_role_emailuser", member, "reader"], "expect": 0},
        {"name": "remove-non-db", "request": ["remove_emailuser", "LDAP", member], "expect": -1,
         "inspect": {"roles": {"database": "usermgr.db", "params": [member],
                               "sql": "SELECT count(*) FROM UserRole WHERE email=?"}}},
        {"name": "read-local-member", "request": ["get_emailuser", member]},
        {"name": "group-conflict", "request": ["update_emailuser_id", reader, member], "expect": -1,
         "inspect": {
             "owner": {"params": [rid], "sql": "SELECT owner_id FROM RepoOwner WHERE repo_id=?"},
             "member": {"database": "groupmgr.db", "params": [reader, member],
                        "sql": "SELECT user_name FROM GroupUser WHERE user_name IN (?,?) ORDER BY user_name"},
             "reader": {"database": "usermgr.db", "params": [reader],
                        "sql": "SELECT email FROM EmailUser WHERE email=?"},
         }},
    ]


def batches(steps):
    """有即时 SQL 断言时先检查再执行下一步，避免被后续写入覆盖。"""
    pending = []
    for step in steps:
        pending.append(step)
        if "inspect" in step:
            yield pending, step["inspect"]
            pending = []
    if pending:
        yield pending, {}


def execute(api, server, db, steps):
    cases = []
    for batch, queries in batches(steps):
        result = server.run(HERE / "ccnet_probe.py", {
            "pid": server.evidence["pid"], "steps": batch, "inspect": queries if db is None else {},
        })
        require(len(result["cases"]) == len(batch), "客户端未执行完整批次")
        checks = result["inspect"] if db is None else mysql_inspect(api, db, queries)
        require(set(checks) == set(queries), "缺少持久化检查")
        cases.extend(result["cases"])
        if checks:
            cases[-1]["inspect"] = checks
    return cases


def connect(api, server):
    api.docker("cp", HERE / "read_rpc_matrix.py", f"{server.container_id}:/tmp/read_rpc_matrix.py")


def sandbox(api, snapshot):
    return api.MySQLSandbox() if snapshot is not None else nullcontext()


def prepare(api, root, backend):
    with TemporaryDirectory(prefix="ccnet-seed-") as tmp:
        original = Path(tmp)
        repos, snapshot, source = api.prepare(backend, original)
        with sandbox(api, snapshot) as db:
            if db is not None:
                db.restore(snapshot)
            with api.CServer(original, db) as server:
                connect(api, server)
                ids = server.run(HERE / "ccnet_probe.py", {
                    "pid": server.evidence["pid"], "seed": secrets.token_hex(16),
                })
                server.stop_and_export(root)
            profile = account_profile(ids, repos["plain"], repos["encrypted"])
            seed_rows(root, db, profile)
            return (ids, repos["encrypted"], profile, db.snapshot() if db is not None else None,
                    server.evidence, source)


def phases(ids, rid, profile, full, tokens):
    initial = identity_cases(ids, full) + list(extra_reads()) + profile["steps"] + partial_writes(rid)
    restart = [s for s in profile["after_restart"] if tokens or s["request"][0] in ACCOUNTS]
    again = [{"name": "final-login", "request": ["validate_emailuser", profile["symbols"]["new"],
                                               profile["after_c_handoff"][1]["request"][3]], "expect": 0}]
    return (initial, restart, profile["after_c_handoff"], again)


def check_changes(api, cases, child):
    # 除了副本间相等，还要求夹具实际触发升级、跨表改名和失败后的部分提交。
    upgraded = [["PBKDF2SHA256$10000$", 148]]
    renamed = [["renamed@example.test"]]
    expected = {
        "wrong-password-does-not-upgrade": {"hash": [[40]]},
        "upgrade-unsalted-sha1": {"hash": upgraded},
        "upgrade-salted-sha256": {"hash": upgraded},
        "rename-updates-references": {
            "owner": renamed, "token": renamed, "peer": [[1]], "group": [[child]],
            "folder": renamed, "quota": [[12345]],
        },
        "remove-non-db": {"roles": [[0]]},
        "group-conflict": {"owner": [["member@example.test"]], "reader": [["reader@example.test"]],
                           "member": [["member@example.test"], ["reader@example.test"]]},
        "remove-user-and-role": {"role": [[0]]},
    }
    observed = {c["name"]: c["inspect"] for c in cases if "inspect" in c}
    for step, fields in expected.items():
        for name, rows in fields.items():
            require(observed.get(step, {}).get(name) == api.digest(rows), f"{step} 的 {name} 未达到预期")


def run_copy(api, root, snapshot, seed, rounds, factory):
    with TemporaryDirectory(prefix="ccnet-copy-") as tmp, sandbox(api, snapshot) as db:
        work = Path(tmp)
        if db is not None:
            db.restore(snapshot)
        current = root
        reports = []
        cases = []
        storage = api.storage_manifest(root)
        tables = (hashlib.sha256(db.snapshot()).hexdigest() if db is not None else
                  {str(p.relative_to(root)): api.file_sha256(p) for p in root.rglob("*.db")})
        for i, steps in enumerate(rounds):
            # 由步骤决定期望角色。传入 C 工厂本身或包裹它的函数都不能通过候选验收。
            original = factory is None or i >= 2
            process = api.CServer if original else factory
            after = work / str(i)
            after.mkdir()
            with process(current, db) as server:
                ev = server.evidence
                require(all(ev[k] == seed[k] for k in ("image", "config", "backend")), "运行环境不同")
                require((ev["sha256"] == seed["sha256"]) == original, "服务端身份不符")
                reports.append({k: ev[k] for k in ("container", "pid", "sha256", "image")})
                connect(api, server)
                cases.extend(execute(api, server, db, steps))
                server.stop_and_export(after)
            require(api.storage_manifest(after) == storage, "身份查询或变更影响了仓库存储")
            current = after
        require(reports[0]["sha256"] == reports[1]["sha256"], "重启程序发生变化")
        before_handoff = len(rounds[0]) + len(rounds[1])
        require({s["method"] for s in cases[:before_handoff]}.issuperset(ACCOUNTS),
                "接管前账号方法覆盖不全")
        return {
            "processes": reports, "cases": cases,
            "input_sha256": api.digest([tables, storage]),
            **({"mysql_uuid": db.query("SELECT @@server_uuid")} if db is not None else {}),
        }


def compare(api, results, seed):
    names = [c["name"] for c in results[0]["cases"]]
    require(names and len(names) == len(set(names)), "用例名为空或重复")
    containers = [p["container"] for r in results for p in r["processes"]]
    require(len(containers) == len(set(containers)) and seed["container"] not in containers, "实例重复")
    require(len({r["input_sha256"] for r in results}) == 1, "起始数据库或存储快照不一致")
    if seed["backend"] == "mysql":
        require(len({r["mysql_uuid"] for r in results}) == len(results), "MySQL 实例重复")
    for index, run in enumerate(results[1:], 2):
        require(len(run["cases"]) == len(names), "执行步数不符")
        for left, right in zip(results[0]["cases"], run["cases"]):
            if left != right:
                fields = sorted(k for k in left.keys() | right.keys() if left.get(k) != right.get(k))
                raise ValueError(f"第 {index} 份副本 {left['name']} 不符，字段 {fields}")
    return api.digest(results[0]["cases"])


def run(api, backend, candidate=None, *, full_identity=False, tokens=False):
    """默认验账号，群组、组织和同步令牌各有独立开关。写操作和每次重启均在新副本内。"""
    require(backend in ("sqlite", "mysql"), "未知数据库后端")
    with TemporaryDirectory(prefix="ccnet-frozen-") as tmp:
        root = Path(tmp)
        ids, rid, profile, snapshot, seed, source = prepare(api, root, backend)
        rounds = phases(ids, rid, profile, full_identity, tokens)
        copies = [None, None] if candidate is None else [None, None, candidate]
        results = [run_copy(api, root, snapshot, seed, rounds, factory) for factory in copies]
        digest = compare(api, results, seed)
        check_changes(api, results[0]["cases"], ids["groups"][1])
        return {
            "backend": backend, "candidate_checked": candidate is not None,
            "v2_cases": len(identity_cases(ids, full_identity)), "v5_tokens": tokens,
            "c_revision": api.REVISION, "client": seed["client"],
            "calls": sum(map(len, rounds)), "account_methods": len(ACCOUNTS), "sha256": digest,
            "cases": results[0]["cases"],
            "instances": [{k: v for k, v in r.items() if k != "cases"} for r in results],
            **({"mysql_version": source["mysql_version"]} if snapshot is not None else {}),
        }
