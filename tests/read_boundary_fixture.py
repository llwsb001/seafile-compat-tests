"""只在新建隔离副本中复现只读 Searpc 的错误与无错误码降级。"""

from contextlib import closing, contextmanager, nullcontext
import hashlib
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from uuid import UUID

HERE = Path(__file__).resolve().parent
REVISION = "6b13248efe65bf743883998050197dd80839843b"
CLIENT = "/opt/c-src/python/seafile/rpcclient.py"
TABLES = ("Repo", "RepoSize", "RepoFileCount", "SystemInfo", "RepoTrash", "RepoOwner", "VirtualRepo")
TRASH_OWNER = "boundary@example.test"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def batches(ids):
    """每项固定请求和完整原始 JSON。表名仅从白名单选择。"""
    rid = ids["plain"]
    virtual = ["get_virtual_repo", rid, "/docs", None]
    no_error = {"ret": None}

    def error(ret, code, message="Argument should not be null"):
        return {"ret": ret, "err_code": code, "err_msg": message}

    return {
        "arguments": [
            ("trash-null-id", ["get_trash_repo_owner", None], error(None, 503)),
            ("filename-null-id", ["seafile_is_valid_filename", None, "ok.txt"], error(-1, 503)),
            ("filename-null-name", ["seafile_is_valid_filename", rid, None], error(-1, 503)),
            ("filename-both-null", ["seafile_is_valid_filename", None, None], error(-1, 503)),
            ("virtual-missing", ["get_virtual_repo", rid, "/no-such-path", None], no_error),
        ],
        "Repo": [
            ("count", ["seafile_count_repos"], error(-1, 500, "Failed to count repos from db")),
            ("all", ["seafile_get_repo_list", -1, -1, None, 0], no_error),
            ("orphan", ["seafile_get_orphan_repo_list"], no_error),
            ("search", ["seafile_search_repos_by_name", "plain-repo"], no_error),
        ],
        "RepoSize": [
            ("storage", ["get_total_storage"], error(-1, 500, "Failed to get total storage occupation from db.")),
        ],
        "RepoFileCount": [
            ("files", ["get_total_file_number"], error(-1, 500, "Failed to get total file number from db.")),
        ],
        "SystemInfo": [
            ("default-id", ["get_system_default_repo_id"], no_error),
        ],
        "RepoTrash": [
            ("trash-list", ["get_trash_repo_list", -1, -1], error(None, 500, "Failed to get trashed repo from db.")),
            ("trash-owner", ["get_trash_repo_owner", ids["trash"]], no_error),
        ],
        "RepoOwner": [
            ("owned", ["seafile_list_owned_repos", "fixture@local", 0, -1, -1], no_error),
        ],
        "VirtualRepo": [("virtual", virtual, no_error)],
        "invalid-mapping": [("virtual-invalid-id", virtual, error(None, 503, "Invalid repo id"))],
    }


def controls(ids):
    # 每个查询在故障前后都必须读到实际数据。异常映射与缺表使用相同请求。
    requests = {name: request for table, steps in batches(ids).items() if table in TABLES
                for name, request, _ in steps}
    requests["library"] = ["seafile_get_repo", ids["plain"]]
    requests["empty-file"] = ["seafile_get_file_id_by_path", ids["plain"], "/docs/sub/empty.txt"]
    return requests


@contextmanager
def fault(execute, name, ids):
    if name == "arguments":
        yield
        return
    if name == "invalid-mapping":
        vid, bad = UUID(ids["virtual"]), "x" * 36
        apply = f"UPDATE VirtualRepo SET repo_id='{bad}' WHERE repo_id='{vid}'"
        restore = f"UPDATE VirtualRepo SET repo_id='{vid}' WHERE repo_id='{bad}'"
    else:
        require(name in TABLES, "未知故障表")
        apply = f"ALTER TABLE {name} RENAME TO Boundary_{name}"
        restore = f"ALTER TABLE Boundary_{name} RENAME TO {name}"
    execute(apply)
    try:
        yield
    finally:
        execute(restore)


def database_digest(api, root, db):
    if db is not None:
        return hashlib.sha256(db.snapshot()).hexdigest()
    # 临时改表名会修改 SQLite 页计数及 DDL 的标识符引号。比较全部表定义、索引和记录。
    files = {}
    for path in sorted(root.rglob("*.db")):
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            statements = []
            for line in conn.iterdump():
                if line.startswith("CREATE "):
                    for table in TABLES:
                        line = line.replace(f'"{table}"', table)
                statements.append(line)
            files[str(path.relative_to(root))] = api.digest(statements)
    require(len(files) == 5, "SQLite 数据文件不全")
    return api.digest(files)


def sandbox(api, snapshot):
    return api.MySQLSandbox() if snapshot is not None else nullcontext()


def connect(api, server, db):
    network = "none" if db is None else "container:" + db.container_id
    settings = api.docker("inspect", "--format", "{{.HostConfig.NetworkMode}} {{len .Mounts}}", server.container_id)
    require(settings == network + " 0", "测试容器未与外部网络和挂载隔离")
    for filename in ("read_rpc_matrix.py", "read_boundary_fixture.py"):
        api.docker("cp", HERE / filename, f"{server.container_id}:/tmp/{filename}")


def probe(server, ids, phase):
    return server.run(HERE / "read_boundary_probe.py", {
        "pid": server.evidence["pid"], "ids": ids, "phase": phase, "backend": server.evidence["backend"],
    })


def prepare(api, backend, root):
    with TemporaryDirectory(prefix="read-boundary-source-") as tmp:
        original = Path(tmp)
        ids, snapshot, source = api.prepare(backend, original)
        require((snapshot is None) == (backend == "sqlite"), "快照后端不符")
        with sandbox(api, snapshot) as db:
            if db is not None:
                db.restore(snapshot)
            with api.CServer(original, db) as server:
                connect(api, server, db)
                ids["trash"] = probe(server, ids, "seed")["trash"]
                server.stop_and_export(root)
            seed = server.evidence
            require(seed["revision"] == REVISION and seed["backend"] == backend and seed["client"] == CLIENT,
                    "造数服务与原版或客户端不符")
            require(len(set(ids.values())) == 4 and all(str(UUID(x)) == x for x in ids.values()), "库 ID 不符")
            # 专用样本必须有真正可读的孤立库，否则无法区分恢复后的空列表与持续查询失败。
            sql = f"DELETE FROM RepoOwner WHERE repo_id='{ids['encrypted']}'"
            if db is None:
                path = root / "seafile-data/seafile.db"
                with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as conn:
                    conn.execute(sql)
                    conn.commit()
            else:
                db.query(sql)
                snapshot = db.snapshot()
            return ids, snapshot, seed, source


def execute(api, server, db, ids):
    before = probe(server, ids, "controls")
    cases = []

    # SQLite 在服务容器内操作其私有文件。MySQL 只给临时沙箱的管理连接执行固定 DDL。
    def mysql(sql):
        db._admin(("USE seafile_db; " + sql).encode())

    for name, steps in batches(ids).items():
        with fault(mysql, name, ids) if db is not None else nullcontext():
            observed = probe(server, ids, name)
        require(len(observed) == len(steps), "故障请求缺失")
        for row, (key, request, expected) in zip(observed, steps):
            require(row["name"] == key and row["method"] == request[0] and row["request"] == api.digest(request)
                    and row["json"] == api.digest(expected) and row["err_code"] == expected.get("err_code")
                    and row["followup"]["json"] == api.digest({"ret": 1}), f"{key} 证据不符")
        cases.extend(observed)
    require(before == probe(server, ids, "controls"), "恢复后协议响应或客户端解码发生变化")
    require([(r["name"], r["request"]) for r in before] == [(k, api.digest(v)) for k, v in controls(ids).items()],
            "健康状态回读不完整")
    return before, cases


def run_copy(api, root, ids, snapshot, seed, candidate):
    with TemporaryDirectory(prefix="read-boundary-after-") as tmp, sandbox(api, snapshot) as db:
        if db is not None:
            db.restore(snapshot)
        current = root
        business = {k: ids[k] for k in ("plain", "virtual", "encrypted")}
        before = api.inventory(root, business, db)
        storage = api.storage_manifest(root)
        tables = database_digest(api, root, db)
        processes = []
        for restart in (False, True):
            original = candidate is None or restart
            factory = api.CServer if original else candidate
            after = Path(tmp) / ("reopened" if restart else "restored")
            after.mkdir()
            with factory(current, db) as server:
                ev = server.evidence
                require(all(ev[k] == seed[k] for k in ("image", "config", "backend", "client")), "运行环境不符")
                require((ev["sha256"] == seed["sha256"]) == original, "服务端身份不符")
                processes.append({k: ev[k] for k in ("container", "pid", "sha256", "image")})
                connect(api, server, db)
                if restart:
                    require(probe(server, ids, "controls") == healthy, "原版 C 接管回读不符")
                else:
                    healthy, cases = execute(api, server, db, ids)
                server.stop_and_export(after)
            require(database_digest(api, after, db) == tables, "临时故障恢复后数据库发生变化")
            require(api.inventory(after, business, db) == before, "业务库清单发生变化")
            require(api.storage_manifest(after) == storage, "对象清单发生变化")
            current = after
        return {
            "processes": processes, "cases": cases, "controls": healthy,
            "database_sha256": tables, "storage_sha256": storage["sha256"],
            "input_sha256": api.digest([before, storage, tables]),
            **({"mysql_uuid": db.query("SELECT @@server_uuid")} if db is not None else {}),
        }


def compare(api, results, seed):
    containers = [p["container"] for item in results for p in item["processes"]]
    require(len(set(containers + [seed["container"]])) == len(containers) + 1, "服务实例重复")
    require(len({item["input_sha256"] for item in results}) == 1, "输入快照不一致")
    if seed["backend"] == "mysql":
        require(len({item["mysql_uuid"] for item in results}) == len(results), "MySQL 实例重复")
    for index, other in enumerate(results[1:], 2):
        for group in ("controls", "cases"):
            left, right = results[0][group], other[group]
            require(len(left) == len(right) > 0, "回放步数不符")
            for a, b in zip(left, right):
                require(a == b, f"第 {index} 份副本 {a['name']} 的响应不一致")
    return api.digest([results[0]["controls"], results[0]["cases"]])


def run(api, backend, candidate=None):
    """api 为 Rust 的 ci.baseline.replay。候选工厂接收本次副本目录和临时 MySQL 实例或 None。"""
    require(backend in ("sqlite", "mysql") and api.REVISION == REVISION, "后端或 C 基线不符")
    with TemporaryDirectory(prefix="read-boundary-seed-") as tmp:
        root = Path(tmp)
        ids, snapshot, seed, source = prepare(api, backend, root)
        copies = [None, None] if candidate is None else [None, None, candidate]
        results = [run_copy(api, root, ids, snapshot, seed, factory) for factory in copies]
        digest = compare(api, results, seed)
        cases, healthy = results[0]["cases"], results[0]["controls"]
        return {
            "backend": backend, "candidate_checked": candidate is not None,
            "c_revision": api.REVISION, "client": seed["client"], "service": api.SERVICE,
            "cases": cases, "controls": healthy, "matched_cases": len(cases), "sha256": digest,
            "calls": 2 * (2 * len(cases) + 3 * len(healthy)),
            "instances": [{k: v for k, v in r.items() if k not in ("cases", "controls")} for r in results],
            **({"mysql_version": source["mysql_version"]} if backend == "mysql" else {}),
        }
