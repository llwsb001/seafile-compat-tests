"""隔离九个库，逐表复现软删除的部分成功和恢复事务的错误路径。"""

from contextlib import nullcontext
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID

HERE = Path(__file__).resolve().parent
fx = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_fixture.py")))
sql, require = fx.sql, fx.require
TABLES = ("Repo", "RepoOwner", "Branch", "RepoHead", "RepoSize", "RepoInfo", "RepoTrash", "GarbageRepos")
# 操作、表、原始错误消息、停服后该库各表行数（按 TABLES 顺序）。
FAULTS = (
    ("INSERT", "Repo", None, "01111100"),
    ("INSERT", "RepoOwner", "DB error: Insert Repo Owner.", "00000010"),
    ("INSERT", "Branch", "DB error: Insert Branch.", "00000010"),
    ("INSERT", "RepoHead", "DB error: Set RepoHead.", "00000010"),
    ("INSERT", "RepoSize", "DB error: Insert Repo Size.", "00000010"),
    ("INSERT", "RepoInfo", "DB error: Insert Repo Info.", "00000010"),
    ("DELETE", "RepoTrash", "DB error: delete from RepoTrash.", "00000010"),
    ("DELETE", "Repo", "Failed to delete repo from db", "11110110"),
    ("INSERT", "RepoTrash", None, "00000000"),
)


def triggers(ids, mysql):
    require(len(set(ids)) == len(ids) == len(FAULTS) and all(str(UUID(r)) == r for r in ids),
            "拒写库缺失、重复或格式不符")
    for i, ((op, table, _, _), rid) in enumerate(zip(FAULTS, ids, strict=True)):
        condition = f"{'NEW' if op == 'INSERT' else 'OLD'}.repo_id='{rid}'"
        prefix = f"CREATE TRIGGER reject{i} BEFORE {op} ON {table}"
        if mysql:
            yield (prefix + f" FOR EACH ROW BEGIN IF {condition} THEN "
                   "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='fixture'; END IF; END")
        else:
            yield prefix + f" WHEN {condition} BEGIN SELECT RAISE(ABORT,'fixture'); END"


def reject(root, db, ids):
    statements = list(triggers(ids, db is not None))
    if db is not None:
        db._admin(("USE seafile_db;\nDELIMITER $$\n" + "$$\n".join(statements) + "$$\nDELIMITER ;\n").encode())
        found = db._admin(b"SELECT trigger_name FROM information_schema.triggers WHERE trigger_schema='seafile_db'")
        require(set(found.decode().splitlines()) == {f"reject{i}" for i in range(len(ids))}, "MySQL 拒写触发器缺失")
    else:
        fx.cc.seed_rows(root, None, {"seed": [{"sql": s, "params": []} for s in statements]})


def batch(api, server, requests):
    payload = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
    payload.update(client_sha256=fx.CLIENT_SHA256, queries={}, batch=[{"request": r} for r in requests])
    calls = server.run(HERE / "repo_trash_probe.py", payload)
    require([c["request"] for c in calls] == [api.digest(r) for r in requests], "拒写请求或次序不符")
    return calls


def counts(rows, rid):
    return "".join(str(sum(row[1] == rid for row in rows[t])) for t in TABLES)


def storage(api, root):
    # 空库没有实际 FS 或块文件。保留所有路径，意外增加对象也应失败。
    directory = root / "seafile-data/storage"
    files = {p.relative_to(directory).as_posix(): api.file_sha256(p)
             for p in directory.rglob("*") if p.is_file()}
    return {"files": len(files), "sha256": api.digest(files)}


def prepare(api, backend, tmp, programs, sql_dir):
    stage, root = tmp / "install", tmp / "seed"
    stage.mkdir()
    root.mkdir()
    with (api.MySQLSandbox() if backend == "mysql" else nullcontext()) as db:
        info = fx.first.install(api, stage, db, sql_dir if db else None)
        with api.CServer(stage, db) as server:
            info["process"] = fx.identify(api, server, db, programs, True)
            fx.first.Session(api, server, db, []).wait_template()
            created = batch(api, server, [
                ["seafile_create_repo", f"fixture{i}", "faults", "Test@Example.Test", None, 2, None, None]
                for i in range(len(FAULTS))])
            ids = [str(UUID(json.loads(c["text"])["ret"])) for c in created]
            for call, rid in zip(created, ids, strict=True):
                require(call["typed"] == {"ret": rid}, "原版造数库 ID 不符")
            removed = batch(api, server, [[sql.DESTROY, rid] for rid in ids[:7]])
            require(all(c["text"] == '{"ret":0}' and c["typed"] == {"ret": 0} for c in removed), "原版删库失败")
            server.stop_and_export(root)
        rows, other = fx.first.stopped(api, root, db)
        counters = sql.stopped(api, root, db)[2] if db else {}
        require([counts(rows, rid) for rid in ids] == ["00000010"] * 7 + ["11110100"] * 2, "拒写前状态不符")
        for i, rid in enumerate(ids):
            head = fx.target(rows, "RepoTrash" if i < 7 else "Branch", rid)[3]
            require(fx.commit(root, rid, head)["root_id"] == fx.v1.ZERO, "拒写种子缺少空库提交")
        info.update(storage=storage(api, root), rows_sha256=api.digest(rows))
        return SimpleNamespace(info=info, root=root, ids=ids, rows=rows, counters=counters, other=other,
                               snapshot=db.snapshot() if db else None)


def check(api, ids, calls, rows):
    cases = []
    for i, ((op, table, msg, expected), rid, call) in enumerate(zip(FAULTS, ids, calls, strict=True)):
        method = sql.RESTORE if i < 7 else sql.DESTROY
        raw = {"ret": -1, "err_code": 500, "err_msg": msg} if msg else {"ret": 0}
        decoded = {"error": msg} if msg else raw
        require(call["text"] == fx.first.compact(raw) and api.canonical(call["typed"]) == api.canonical(decoded),
                f"{op} {table} 响应或解码不符")
        require(counts(rows, rid) == expected, f"{op} {table} 拒写后各表残留不符")
        cases.append({"name": f"{op}-{table}", "method": method, "counts": expected,
                      "request": api.digest([method, f"$repo{i}"]), "error": raw.get("err_code"),
                      "raw": hashlib.sha256(call["text"].encode()).hexdigest(), "decoded": api.digest(decoded)})
    return cases


def copy_run(api, seed, factory, programs):
    with TemporaryDirectory(prefix="trash-fault-copy-") as tmp, fx.cc.sandbox(api, seed.snapshot) as db:
        current, after = Path(tmp) / "input", Path(tmp) / "after"
        shutil.copytree(seed.root, current)
        after.mkdir()
        report = {}
        if db is not None:
            db.restore(seed.snapshot)
            report["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(report["mysql_uuid"] != seed.info["mysql_uuid"] and
                    api.docker("inspect", "--format", "{{.Image}}", db.container_id) == seed.info["mysql_image"],
                    "MySQL 故障副本来源不符")
        # 首次还原可能显式写出列的默认字符集。复用首文件规则验证初始快照，
        # 装好触发器后仍直接比较模式、其余表与自增计数。
        require(fx.first.stopped(api, current, db) == (seed.rows, seed.other)
                and storage(api, current) == seed.info["storage"], "故障初始快照不符")
        schema_before = sql.stopped(api, current, db)[1]
        reject(current, db, seed.ids)
        before, schema, keys = sql.stopped(api, current, db)
        require(before == seed.rows and keys == seed.counters and schema != schema_before, "安装拒写条件时改变数据或未生效")
        report["input_sha256"] = api.digest([before, schema, keys, seed.info["storage"]])
        with (factory or api.CServer)(current, db, config_append="") as server:
            report["processes"] = [fx.identify(api, server, db, programs, factory is None)]
            calls = batch(api, server, [[sql.RESTORE if i < 7 else sql.DESTROY, r] for i, r in enumerate(seed.ids)])
            server.stop_and_export(after)
        rows, other, counters = sql.stopped(api, after, db)
        report["storage"] = storage(api, after)
        require(other == schema and report["storage"] == seed.info["storage"], "拒写时改变其他表、模式或存储对象")
        report["cases"] = check(api, seed.ids, calls, rows)
        # 删除活动行失败时已经留下回收站记录。先验证秒值，再统一该次调用的时钟。
        normalized = deepcopy(rows)
        trash = fx.target(normalized, "RepoTrash", seed.ids[7])
        report["del_time"] = sql.in_window(trash[7], calls[7]["window"])
        report["window"] = calls[7]["window"]
        trash[7] = "$del_time"
        report["state_sha256"] = api.digest([normalized, counters])
        return report


def compare(api, seed, backend, copies):
    require(len({c["state_sha256"] for c in copies}) == 1, "拒写后的表、主键或自增状态不符")
    return fx.cc.compare(api, copies, {"backend": backend, "container": seed.info["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == fx.share.REVISION and backend in ("sqlite", "mysql"), "原版或后端不符")
    programs = {}
    with TemporaryDirectory(prefix="trash-faults-") as tmp:
        seed = prepare(replay, backend, Path(tmp), programs, sql_dir)
        copies = [copy_run(replay, seed, None, programs) for _ in range(2)]
        digest = compare(replay, seed, backend, copies)
        if candidate is not None:
            copies.append(copy_run(replay, seed, candidate, programs))
            compare(replay, seed, backend, copies)
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": fx.share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": seed.info, "cases": copies[0]["cases"], "calls": len(FAULTS), "sha256": digest,
                "instances": [{k: v for k, v in c.items() if k != "cases"} for c in copies]}
