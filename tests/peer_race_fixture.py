"""并发设备登记与吊销。只运行冻结授权样本的独立副本。"""

from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import runpy
import select
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
PROBE = HERE / "peer_race_probe.py"
tokens = SimpleNamespace(**runpy.run_path(str(HERE / "sync_token_fixture.py")))
require, share = tokens.require, tokens.share
USER = "member@example.test"
CASES = ("paired", "unpaired", "device")
PHASES = ("steps", "after_restart", "after_c_handoff")


def key(label):
    return hashlib.sha256(("peer race " + label).encode()).hexdigest()[:40]


def seed():
    statements = [{"sql": "INSERT INTO RepoGroup (repo_id, group_id, user_name, permission) VALUES (?, ?, ?, ?)",
                   "params": [share.ORIGIN, 2, share.OWNER, "rw"]}]
    aliases = {}
    for name in (*CASES, "keep"):
        token = key(name)
        aliases[tokens.probe.fingerprint(token)] = name
        statements.append({"sql": "INSERT INTO RepoUserToken (repo_id,email,token) VALUES (?, ?, ?)",
                           "params": [share.ORIGIN, USER, token]})
        if name in ("paired", "device"):
            statements.append({"sql": "INSERT INTO RepoTokenPeerInfo (token,peer_id,peer_name) VALUES (?, ?, ?)",
                               "params": [token, key("peer-" + name), "initial"]})
    return {"seed": statements}, aliases


def receive(proc):
    require(select.select([proc.stdout], [], [], 20)[0], "等待群组锁或吊销回包超时")
    line = proc.stdout.readline()
    require(line, "并发探针提前退出")
    return json.loads(line)


@contextmanager
def block_groups(db):
    if db is None:  # SQLite 由服务容器内的探针持有群组库锁。
        yield
        return
    # 仅锁定沙箱的群组表，令牌表仍可读写。口令只通过环境传递。
    with subprocess.Popen(
        ["docker", "exec", "-i", "-e", "MYSQL_PWD", db.container_id, "mysql", "--protocol=TCP",
         "-h127.0.0.1", "-u", "root", "--batch", "--skip-column-names", "--unbuffered"],
        env={**os.environ, "MYSQL_PWD": db._root_password}, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as lock:
        try:
            lock.stdin.write(b"LOCK TABLES ccnet_db.GroupUser WRITE; SELECT 1;\n")
            lock.stdin.flush()
            require(receive(lock) == 1, "未取得群组表锁")
            yield
        finally:
            lock.stdin.close()
            lock.wait(timeout=15)


def race(server, db, payload):
    # 旧请求必须等到外部读完两张表才能继续。退出锁连接后再收 HTTP 应答。
    with subprocess.Popen(
        ["docker", "exec", "-i", server.container_id, "uv", "run", "--offline", "--no-project",
         "python", "-u", "/tmp/peer_race_probe.py"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
    ) as proc:
        with block_groups(db):
            proc.stdin.write(json.dumps(payload).encode() + b"\n")
            proc.stdin.flush()
            case = receive(proc)
            if db is not None:
                waiting = db._admin(b"SELECT COUNT(*) FROM performance_schema.metadata_locks "
                                    b"WHERE OBJECT_SCHEMA='ccnet_db' AND OBJECT_NAME='GroupUser' "
                                    b"AND LOCK_STATUS='PENDING'")
                require(int(waiting) == 1, "没有唯一的群组查询等待者")
                digest = tokens.probe.fingerprint(payload["token"])
                case["middle"] = [sum(row[1] == digest for row in rows) for rows in tokens.mysql_rows(db).values()]
        proc.stdin.write(b"release\n")
        proc.stdin.flush()
        case["inflight"] = receive(proc)
        require(proc.wait(timeout=15) == 0, "并发探针失败")
        return case


def state(rows):
    users, peers = rows[tokens.USERS], rows[tokens.DEVICES]
    require(all(r[2:] == [share.ORIGIN, USER] for r in users), "令牌归属变化")
    require(all(r[2] == key("peer-" + r[1]) for r in peers), "设备归属变化")
    return {"users": [r[1] for r in users], "peers": sorted([r[1], r[4]] for r in peers)}


def run_copy(api, root, db, factory, backend, programs):
    spec, aliases = seed()
    with TemporaryDirectory(prefix="peer-race-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        tokens.cc.seed_rows(current, db, spec)
        rows, other, storage = tokens.stopped_state(api, current, db, aliases)
        require(state(rows) == {"users": [*CASES, "keep"], "peers": [["device", "initial"], ["paired", "initial"]]},
                "并发起始状态不符")
        result = {"processes": [], "cases": [], "input_sha256": api.digest([rows, other, storage])}
        if db is not None:
            result["mysql_uuid"] = db.query("SELECT @@server_uuid")
        committed = None
        for phase in PHASES:
            original = factory is None or phase == "after_c_handoff"
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            record = {"name": phase}
            with make(current, db, config_append="") as server:
                result["processes"].append(share.identify(api, server, backend, db, original, programs))
                base = {"pid": server.evidence["pid"], "repo": share.ORIGIN, "user": USER, "sqlite": db is None}
                if phase == "steps":
                    tokens.cc.connect(api, server)
                    for file in (HERE / "ccnet_probe.py", PROBE):
                        api.docker("cp", file, f"{server.container_id}:/tmp/{file.name}")
                    for name in ("keep", *CASES):
                        payload = dict(base, case=name, token=key(name), peer=key("peer-" + name))
                        record[name] = server.run(PROBE, payload) if name == "keep" else race(server, db, payload)
                record["read"] = server.run(PROBE, dict(base, read={n: key(n) for n in (*CASES, "keep")}))
                server.stop_and_export(after)
            rows, unchanged, objects = tokens.stopped_state(api, after, db, aliases)
            require((unchanged, objects) == (other, storage), "并发登记改变了其他业务行或对象")
            if committed is None:
                committed = rows
            else:
                require(rows == committed, "重启或接管改变了令牌或设备字段")
            result["cases"].append({**record, **state(rows)})
            current = after
        return result


def expected(backend, original):
    # C SQLite 群组库遇锁提前返回 403，单条多表删除失败。C MySQL 留下迟到的设备行。
    busy = original and backend == "sqlite"
    users = ["keep"]
    if original:
        users = ["paired", "unpaired", "keep"] if busy else ["unpaired", "keep"]
    peers = [["keep", "late"]]
    if original:
        peers += [["paired", "initial"]] if busy else [[name, "late"] for name in CASES]
    reads = {name: [200, 200] if name in users else [403, 403] for name in (*CASES, "keep")}
    cases = [{"name": p, "users": users, "peers": sorted(peers), "read": reads} for p in PHASES]
    cases[0]["keep"] = 200
    for name in CASES:
        failed = busy and name != "device"
        cases[0][name] = {
            "pending": not busy, "inflight": 403 if busy else 200,
            "rpc": [-1, 500, "DB error"] if failed else [0, None, None],
            "middle": [int(name in users), int(busy and name == "paired")],
        }
    return cases


def verify(backend, report):
    copies = report["instances"]
    require(report["equivalent"] is False, "并发登记须单列兼容例外")
    tokens.verify_isolation(backend, copies, len(PHASES))
    for i, copy in enumerate(copies):
        require(copy["cases"] == expected(backend, i < 2), f"并发设备登记副本 {i + 1} 不符")


def run(api, backend, candidate, *, sql_dir):
    require(api.REVISION == tokens.REVISION and backend in ("sqlite", "mysql") and candidate is not None,
            "并发登记基线、后端或候选不符")
    copies, programs = [], {}
    with TemporaryDirectory(prefix="peer-seed-") as tmp:
        root = Path(tmp)
        snapshot, source = tokens.data.prepare(api, backend, root, "granted", sql_dir)
        for factory in (None, None, candidate):
            with tokens.cc.sandbox(api, snapshot) as db:
                if db is not None:
                    require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) ==
                            source["mysql_image"], "MySQL 镜像不同")
                    db.restore(snapshot)
                copies.append(run_copy(api, root, db, factory, backend, programs))
    tokens.cc.compare(api, copies[:2], {"backend": backend, "container": None})
    report = {"equivalent": False, "instances": copies}
    verify(backend, report)
    return report
