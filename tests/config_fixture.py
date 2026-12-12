"""按每端的两份 C 回放服务配置和历史期限，可再核对一份 Rust 候选。"""

from contextlib import closing
import hashlib
from pathlib import Path
import runpy
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID

HERE = Path(__file__).resolve().parent
cc = SimpleNamespace(**runpy.run_path(str(HERE / "ccnet_fixture.py")))
require = cc.require
V5 = "0075496eb068ec4524f9eeec940abc79c4f05d4d3fb6fe9e06a682d343272349"
METHODS = {f"{op}_server_config_{kind}" for op in ("get", "set")
           for kind in ("int", "int64", "boolean", "string")}


def profile():
    return cc.frozen("v5/config.json", V5)["profiles"]["sqlite-config"]


def rounds_for(backend, repo):
    require(backend in ("sqlite", "mysql") and str(UUID(repo)) == repo, "后端或库 ID 不符")
    item = profile()
    data = cc.substitute(item, {**item["symbols"], "repo": repo})
    rounds = [data[phase] for phase in ("steps", "after_restart", "after_c_handoff")]
    require(list(map(len, rounds)) == [47, 4, 4], "冻结步骤缺失")
    controls = {
        "history-from-file": 12, "history-from-database": 23, "negative-history-means-keep-all": -1,
        "history-after-restart": 23, "C-reads-history-override": 23,
        "long-string-stores-first-255-bytes": 0 if backend == "sqlite" else -1,
    }

    def probe(name, request, value):
        return {"name": name, "request": request, "expect": value}

    rounds[0].extend([
        probe("null-db-fallback", ["get_server_config_int", "compat", "int32-overflow"], -1),
        probe("duplicate-first", ["get_server_config_string", "compat", "duplicate"], "first"),
        probe("duplicate-update", ["set_server_config_string", "compat", "duplicate", " written "], 0),
        probe("duplicate-read", ["get_server_config_string", "compat", "duplicate"], "written"),
        probe("case-folding", ["get_server_config_string", "COMPAT", "DUPLICATE"],
              "written" if backend == "mysql" else None),
        probe("null-update", ["set_server_config_int", "compat", "int32-overflow", 71], 0),
        probe("null-updated", ["get_server_config_int", "compat", "int32-overflow"], 71),
        probe("exact-255", ["set_server_config_string", "compat", "limit", "界" * 85 + "after"], 0),
        probe("exact-255-read", ["get_server_config_string", "compat", "limit"], "界" * 85),
        probe("fail-insert", ["set_server_config_int", "compat", "reject", 123], -1),
        probe("fail-insert-unchanged", ["get_server_config_string", "compat", "reject"], None),
        probe("fail-update", ["set_server_config_int", "compat", "reject-update", 456], -1),
        probe("fail-update-unchanged", ["get_server_config_string", "compat", "reject-update"], "old"),
    ])
    rounds[1].append(probe("restart-dups", ["get_server_config_string", "compat", "duplicate"], "written"))
    rounds[2].append(probe("C-continues", ["set_server_config_int", "history", "keep_days", 51], 0))
    rounds.append([probe("C-restarted", ["get_repo_history_limit", repo], 51)])

    # 使用十六进制读回数据库原字节，包括按字节截断后不完整的 UTF-8。
    primary = "rowid" if backend == "sqlite" else "id"
    sql = (f"SELECT {primary}, HEX(cfg_group), HEX(cfg_key), "
           f"CASE WHEN value IS NULL THEN NULL ELSE HEX(value) END, property FROM SeafileConf ORDER BY {primary}")
    for steps in rounds:
        for step in steps:
            if step["name"] in controls:
                step["expect"] = controls[step["name"]]
            if step["name"] == "truncated-utf8-response":
                step["raw_expect"] = {} if backend == "sqlite" else {"ret": None}
            if step["request"][0].startswith("set_") or step["name"] in ("restart-dups", "C-restarted"):
                queries = step.setdefault("inspect", {})
                for query in queries.values():
                    query.setdefault("params", [])
                    if backend == "mysql":
                        query["sql"] = query["sql"].replace(" AS BLOB)", " AS BINARY)")
                queries["rows"] = {"sql": sql, "params": []}
    return rounds


def prepare(api, root, backend, config):
    with TemporaryDirectory(prefix="config-seed-") as tmp:
        initial = Path(tmp)
        ids, snapshot, source = api.prepare(backend, initial)
        with cc.sandbox(api, snapshot) as db:
            if db is not None:
                db.restore(snapshot)
            with api.CServer(initial, db, config_append=config) as server:
                server.stop_and_export(root)
                seed = server.evidence
            sql = ("INSERT INTO SeafileConf (cfg_group,cfg_key,value,property) VALUES "
                   "('compat','duplicate','first',31),('compat','duplicate','second',32),"
                   "('compat','int32-overflow',NULL,33),('compat','reject-update','old',34);")
            if db is None:
                path = root / cc.PATHS["seafile.db"]
                with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as conn:
                    conn.executescript(sql + """
                        CREATE TRIGGER fail_insert BEFORE INSERT ON SeafileConf WHEN NEW.cfg_key='reject'
                            BEGIN SELECT RAISE(ABORT,'test insert'); END;
                        CREATE TRIGGER fail_update BEFORE UPDATE ON SeafileConf WHEN NEW.cfg_key='reject-update'
                            BEGIN SELECT RAISE(ABORT,'test update'); END;
                    """)
                    conn.commit()
            else:
                db.query(sql)
                db._admin(b"""USE seafile_db;
                    ALTER TABLE SeafileConf ADD CONSTRAINT reject_fixture
                    CHECK (cfg_key<>'reject' AND (cfg_key<>'reject-update' OR value='old'));""")
            return ids["plain"], db.snapshot() if db is not None else None, seed, source


def execute(api, server, db, steps):
    cc.connect(api, server)
    api.docker("cp", HERE / "ccnet_probe.py", f"{server.container_id}:/tmp/ccnet_probe.py")
    cases = []
    for batch, queries in cc.batches(steps):
        result = server.run(HERE / "config_probe.py", {
            "pid": server.evidence["pid"], "steps": batch, "inspect": queries if db is None else {},
        })
        require(len(result["cases"]) == len(batch), "未完整执行本批请求")
        checks = result["inspect"] if db is None else cc.mysql_inspect(api, db, queries)
        require(set(checks) == set(queries), "持久化检查缺失")
        cases.extend(result["cases"])
        if checks:
            cases[-1]["inspect"] = checks
    return cases


def run_copy(api, root, snapshot, seed, rounds, config, factory):
    with TemporaryDirectory(prefix="config-copy-") as tmp, cc.sandbox(api, snapshot) as db:
        if db is not None:
            db.restore(snapshot)
        current, reports, cases = root, [], []
        storage = api.storage_manifest(root)
        tables = (hashlib.sha256(db.snapshot()).hexdigest() if db is not None else
                  {str(p.relative_to(root)): api.file_sha256(p) for p in root.rglob("*.db")})
        for i, steps in enumerate(rounds):
            original = factory is None or i >= 2
            process = api.CServer if original else factory
            after = Path(tmp) / str(i)
            after.mkdir()
            with process(current, db, config_append=config) as server:
                ev = server.evidence
                require(all(ev[k] == seed[k] for k in ("image", "config", "backend", "client")), "运行环境不同")
                require((ev["sha256"] == seed["sha256"]) == original, "服务端身份不符")
                reports.append({k: ev[k] for k in ("container", "pid", "sha256")})
                cases.extend(execute(api, server, db, steps))
                server.stop_and_export(after)
            require(api.storage_manifest(after) == storage, "配置查询或变更影响仓库存储")
            current = after
        require(reports[0]["sha256"] == reports[1]["sha256"], "重启产物发生变化")
        before = len(rounds[0]) + len(rounds[1])
        require({s["method"] for s in cases[:before]} == METHODS | {"get_repo_history_limit"},
                "接管前配置方法覆盖不全")
        return {
            "processes": reports, "cases": cases, "input_sha256": api.digest([tables, storage]),
            **({"mysql_uuid": db.query("SELECT @@server_uuid")} if db is not None else {}),
        }


def check_writes(api, backend, cases):
    checks = {c["name"]: c["inspect"] for c in cases if "inspect" in c}
    require(checks["write-history-override"]["history"] == api.digest([["23", 0]]), "历史写入内容不符")
    require(checks["write-string-override"]["string"] == api.digest([[" \tSQLite 配置\n ", 0]]),
            "字符串未按原文保存")
    truncation = [[255, "78E7"]] if backend == "sqlite" else []
    require(checks["long-string-stores-first-255-bytes"]["truncation"] == api.digest(truncation),
            "配置截断后的数据库行不符")
    require(checks["exact-255"]["rows"] == checks["fail-insert"]["rows"] == checks["fail-update"]["rows"]
            == checks["restart-dups"]["rows"], "失败写入或重启改变了配置")
    require(checks["restart-dups"]["rows"] != checks["C-continues"]["rows"] == checks["C-restarted"]["rows"],
            "接管后写入未生效或未持久化")


def run(api, backend, candidate=None):
    require(backend in ("sqlite", "mysql"), "未知数据库后端")
    with TemporaryDirectory(prefix="config-frozen-") as tmp:
        root = Path(tmp)
        config = profile()["config_append"]
        repo, snapshot, seed, source = prepare(api, root, backend, config)
        rounds = rounds_for(backend, repo)
        copies = [None, None] if candidate is None else [None, None, candidate]
        results = [run_copy(api, root, snapshot, seed, rounds, config, f) for f in copies]
        digest = cc.compare(api, results, seed)
        check_writes(api, backend, results[0]["cases"])
        return {
            "backend": backend, "candidate_checked": candidate is not None, "client": seed["client"],
            "c_revision": api.REVISION, "config_sha256": hashlib.sha256(seed["config"].encode()).hexdigest(),
            "calls": sum(map(len, rounds)), "phases": list(map(len, rounds)), "sha256": digest,
            "cases": results[0]["cases"], "storage": api.storage_manifest(root),
            "instances": [{k: v for k, v in item.items() if k != "cases"} for item in results],
            **({"mysql_version": source["mysql_version"]} if snapshot is not None else {}),
        }
