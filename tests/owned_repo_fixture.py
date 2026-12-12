"""在各端临时副本检查库摘要补写和 C 接管。只由本模块创建的副本接受造数。"""

from contextlib import closing, nullcontext
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from uuid import UUID

HERE = Path(__file__).resolve().parent
COLUMNS = "repo_id,name,update_time,version,is_encrypted,last_modifier,status,type"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def select(root, db, columns, clause):
    if db is not None:
        rows = db.query(f"SELECT HEX(JSON_ARRAY({columns})) {clause}").splitlines()
        return [json.loads(bytes.fromhex(line)) for line in rows]
    uri = (root / "seafile-data/seafile.db").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        return [list(row) for row in conn.execute(f"SELECT {columns} {clause}")]


def info(root, db):
    rows = select(root, db, COLUMNS, "FROM RepoInfo ORDER BY repo_id")
    require(len({row[0] for row in rows}) == len(rows), "重复的 RepoInfo 主键")
    return {row[0]: row[1:] for row in rows}


def row_ids(root, db):
    key = "id" if db is not None else "rowid"
    return dict(select(root, db, f"repo_id,{key}", "FROM RepoInfo ORDER BY repo_id"))


def other_data(root, db):
    """业务表数据摘要。排除 RepoInfo，该表单独逐列比较。"""
    if db is not None:
        rows = (row for row in db.snapshot().splitlines()
                if row.startswith(b"INSERT INTO ") and not row.startswith(b"INSERT INTO `RepoInfo` "))
        return hashlib.sha256(b"\n".join(rows)).hexdigest()
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*.db")):
        digest.update(path.relative_to(root).as_posix().encode())
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
            for statement in conn.iterdump():
                if statement.startswith("INSERT INTO ") and not statement.startswith('INSERT INTO "RepoInfo" '):
                    digest.update(statement.encode() + b"\n")
    return digest.hexdigest()


def prepare_extra(root, db, ids):
    ids.update(deep="aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa", bad="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb")
    require(all(str(UUID(i)) == i for i in ids.values())
            and len(set(ids.values())) == len(ids), "专用库 ID 无效")
    shared = """
    UPDATE RepoOwner SET owner_id='guest@local' WHERE repo_id='{virtual}';
    DELETE FROM RepoOwner WHERE repo_id='{orphan}';
    DELETE FROM RepoInfo WHERE repo_id='{cache}';
    UPDATE RepoInfo SET last_modifier=NULL,status=1,type='wiki' WHERE repo_id='{nullmod}';
    INSERT INTO RepoOwner (repo_id, owner_id) VALUES ('{bad}','bad@local');
    INSERT INTO RepoTrash (repo_id,repo_name,head_id,owner_id,size,del_time)
    VALUES ('{bad}','broken','{base}','trash@local',12,4102444800);
    INSERT INTO WebAP (repo_id,access_property) VALUES ('{plain}','own'),('{invalid}','private');
    INSERT INTO SharedRepo (repo_id,from_email,to_email,permission) VALUES
       ('{plain}','fixture@local','guest@local','r'),
       ('{virtual}','fixture@local','direct@local','r'),
       ('{deep}','fixture@local','direct@local','rw');
    INSERT INTO VirtualRepo (repo_id,origin_repo,path,base_commit) VALUES ('{deep}','{plain}','/docs/sub','{base}');
    INSERT INTO OrgSharedRepo (repo_id,org_id,from_email,to_email,permission)
    VALUES ('{virtual}',42,'fixture@local','direct@local','r');
    INSERT INTO RepoGroup (repo_id, group_id, user_name, permission)
    VALUES ('{virtual}',101,'fixture@local','rw');
    INSERT INTO OrgGroupRepo (repo_id,org_id,group_id,owner,permission)
    VALUES ('{virtual}',42,101,'fixture@local','r');
    """.format(**ids, base="a" * 40, invalid="x" * 36)
    groups = """
    INSERT INTO `Group` (group_id,group_name,creator_name,timestamp,parent_group_id)
    VALUES (101,'parent','parent@local',100,0),(102,'child','child@local',110,101);
    INSERT INTO GroupUser(group_id,user_name,is_staff) VALUES(102,'guest@local',0);
    INSERT INTO GroupStructure(group_id,path) VALUES(102,'101, 102');
    """
    if db is not None:
        db.query(shared)
        db.query("USE ccnet_db;" + groups)
    else:
        for name, sql in (("seafile-data/seafile.db", shared), ("ccnet/GroupMgr/groupmgr.db", groups)):
            with closing(sqlite3.connect((root / name).as_uri() + "?mode=rw", uri=True)) as conn:
                conn.executescript(sql)


def check_rows(ids, before, actual, expected):
    new, repaired = ids["cache"], ids["nullmod"]
    require(new not in before and before[repaired][4:] == [None, 1, "wiki"], "专用缺行与空值样本不符")
    changed = {key for key in set(before) | set(actual) if before.get(key) != actual.get(key)}
    require(changed == {new, repaired}, "补写的库集合不符")
    require(actual == expected, "补写字段、状态、类型或其它库的数据不符")


def probe(api, server, action, ids=None, prior=None):
    api.docker("cp", HERE / "read_rpc_matrix.py", f"{server.container_id}:/tmp/read_rpc_matrix.py")
    return server.run(HERE / "owned_repo_probe.py", {
        "pid": server.evidence["pid"], "action": action, "ids": ids, "prior": prior,
    })


def sandbox(api, snapshot):
    return api.MySQLSandbox() if snapshot is not None else nullcontext()


def prepare(api, backend, root):
    with TemporaryDirectory(prefix="info-seed-") as tmp:
        original = Path(tmp)
        ids, snapshot, source = api.prepare(backend, original)
        with sandbox(api, snapshot) as db:
            if db is not None:
                db.restore(snapshot)
            with api.CServer(original, db) as server:
                ids.update(probe(api, server, "seed"))
                server.stop_and_export(root)
            expected = info(root, db)
            for role in ("cache", "nullmod"):
                require(expected[ids[role]][:1] == ["list-" + role]
                        and expected[ids[role]][4] == role + "@local", "原版写入的库摘要不符")
            expected[ids["nullmod"]][5:] = [1, "wiki"]
            prepare_extra(root, db, ids)
            return ids, db.snapshot() if db is not None else None, expected, server.evidence, source


def run_one(api, root, ids, snapshot, expected, seed, candidate):
    with sandbox(api, snapshot) as db, TemporaryDirectory(prefix="info-copy-") as tmp:
        instance = {}
        if db is not None:
            db.restore(snapshot)
            instance["mysql_uuid"] = db.query("SELECT @@server_uuid")
        base = Path(tmp)
        after, written = base / "after", base / "written"
        after.mkdir()
        written.mkdir()
        branches = select(root, db, "repo_id,commit_id", "FROM Branch WHERE name='master' ORDER BY repo_id")
        heads = {k: dict(branches)[ids[k]] for k in ("cache", "nullmod")}
        before, storage, other = info(root, db), api.storage_manifest(root), other_data(root, db)
        old_ids = row_ids(root, db)
        instance["input_sha256"] = api.digest([branches, before, old_ids, storage, other])
        factory = api.CServer if candidate is None else candidate
        with factory(root, db) as server:
            instance.update(container=server.container_id, sha256=server.evidence["sha256"])
            require(server.evidence["backend"] == seed["backend"] and server.evidence["image"] == seed["image"],
                    "测试实例的后端或客户端镜像不符")
            require((instance["sha256"] == seed["sha256"]) == (candidate is None), "服务端产物身份不符")
            rpc = probe(api, server, "lists", ids)
            server.stop_and_export(after)
        current = info(after, db)
        check_rows(ids, before, current, expected)
        new_ids = row_ids(after, db)
        require(all(new_ids.get(k) == v for k, v in old_ids.items()), "已有摘要被替换")
        require(other_data(after, db) == other, "补写改变其它表的数据")
        require(api.storage_manifest(after) == storage, "补写改变对象")
        # 完成检查后才启动 C，使用刚导出的副本和同一数据库。
        with api.CServer(after, db) as owner:
            require(owner.evidence["sha256"] == seed["sha256"], "接管进程与造数版本不符")
            updated = probe(api, owner, "handoff", ids, {**heads, "write": True})
            owner.stop_and_export(written)
        require(updated["cache"] != heads["cache"] and updated["nullmod"] == heads["nullmod"], "续写库不符")
        with api.CServer(written, db) as restart:
            require(restart.evidence["sha256"] == seed["sha256"], "重启进程版本不符")
            require(probe(api, restart, "handoff", ids, updated) == updated, "重启后内容发生变化")
        instance.update(parent=heads["cache"], head=updated["cache"], info_sha256=api.digest([current, new_ids]))
        return instance, rpc


def run(api, backend, candidate=None):
    """api 为 Rust 仓库的隔离回放模块。候选工厂接收副本目录和临时数据库。"""
    require(backend in ("sqlite", "mysql"), "未知后端")
    with TemporaryDirectory(prefix="info-frozen-") as tmp:
        root = Path(tmp)
        ids, snapshot, expected, seed, source = prepare(api, backend, root)
        copies = [None, None] if candidate is None else [None, None, candidate]
        runs = [run_one(api, root, ids, snapshot, expected, seed, factory) for factory in copies]
        instances = [instance for instance, _ in runs]
        require(len({i["container"] for i in instances} | {seed["container"]}) == len(runs) + 1,
                "复用了服务实例")
        if snapshot is not None:
            require(len({i["mysql_uuid"] for i in instances}) == len(runs), "复用了 MySQL 实例")
        require(len({i["input_sha256"] for i in instances}) == 1, "输入快照不一致")
        require(len({i["info_sha256"] for i in instances}) == 1, "补写后记录或主键不一致")
        require(all(rpc == runs[0][1] for _, rpc in runs[1:]), "协议回放结果不同")
        return {
            "backend": backend, "candidate_checked": candidate is not None,
            "instances": instances, "matched_cases": len(runs[0][1]["cases"]),
            "calls": runs[0][1]["calls"], "rpc_sha256": api.digest(runs[0][1]),
            **({"mysql_version": source["mysql_version"]} if snapshot is not None else {}),
        }
