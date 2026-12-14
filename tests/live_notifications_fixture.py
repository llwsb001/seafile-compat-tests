# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""用两份原版自比，再在独立候选副本上检查真实通知、断开重连和原版续写。"""

from contextlib import contextmanager
from hashlib import sha256
import os
from pathlib import Path
import re
import runpy
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from uuid import UUID

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
PROBE = HERE / "live_notifications_probe.py"
probe = SimpleNamespace(**runpy.run_path(str(PROBE)))
dav = SimpleNamespace(**runpy.run_path(str(HERE / "seafdav_fixture.py")))
hub, cc, data, web, sql, require = dav.hub, dav.cc, dav.data, dav.web, dav.sql, dav.require
build = SimpleNamespace(**runpy.run_path(str(hub.RUNTIME / "build_sync_consumers.py")))
REPO = probe.REPO
CCNET = "5e3f02483b93f3cdf4b74fe4c60e6b628432f199a60b2d5dc2acbd6bc00d621f"
SCRIPTS = ("ccnet_probe", "first_file_probe", "sync_read_http", "sync_access_probe", "web_access_probe", "zip_tasks_probe",
           "zip_tasks_archive", "seahub_probe", "seafdav_probe")


def network(api, container, expected):
    mode = api.docker("inspect", "--format", "{{.HostConfig.NetworkMode}} {{len .HostConfig.PortBindings}}", container)
    require(mode == expected + " 0", "容器网络未隔离或存在端口映射")


@contextmanager
def notification_db(api, server, db, sql_dir):
    """SQLite 核心不接收 MySQL 环境。仅在它的无外网命名空间启动伴随 ccnet。"""
    if db is not None:
        network(api, db.container_id, "none")
        yield db
        return
    network(api, server.container_id, "none")
    script = (sql_dir / "ccnet.sql").read_bytes()
    require(sha256(script).hexdigest() == CCNET, "通知服务的 ccnet 安装 SQL 不符")
    side = api.MySQLSandbox()
    mode = "container:" + server.container_id
    side.container_id = api.docker(
        "create", "--pull=never", "--rm", "--network", mode, "--tmpfs", "/var/lib/mysql",
        "-e", "MYSQL_ROOT_PASSWORD", "mysql:8.4", "--bind-address=127.0.0.1",
        env={**os.environ, "MYSQL_ROOT_PASSWORD": side._root_password})
    try:
        network(api, side.container_id, mode)
        api.docker("start", side.container_id)
        side._wait_ready()
        side._admin(b"CREATE DATABASE ccnet_db CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci; USE ccnet_db;\n"
                    + script)
        require(len(side._admin(b"SHOW TABLES FROM ccnet_db").splitlines()) == 13
                and not side._admin(b"SHOW DATABASES LIKE 'seafile_db'"), "伴随进程必须只使用独立 ccnet")
        yield side
    finally:
        side._cleanup()


def start_service(api, server, db, dedicated):
    # 单独的只读账号使连接归属可核对。账号只存在于本副本的临时 MySQL，口令不经过 argv。
    user, password = "notify_" + secrets.token_hex(6), secrets.token_hex(24)
    db._admin((f"CREATE USER '{user}'@'%' IDENTIFIED BY '{password}'; "
               f"GRANT SELECT ON ccnet_db.* TO '{user}'@'%';").encode())
    env = {**db.env, "SEAFILE_MYSQL_DB_USER": user, "SEAFILE_MYSQL_DB_PASSWORD": password,
           "NOTIFICATION_SERVER_HOST": probe.HOST, "NOTIFICATION_SERVER_PORT": str(probe.PORT)}
    require(env["SEAFILE_MYSQL_DB_HOST"] == "127.0.0.1" and env["SEAFILE_MYSQL_DB_PORT"] == "3306"
            and env["SEAFILE_MYSQL_DB_CCNET_DB_NAME"] == "ccnet_db", "通知服务的临时库配置不符")
    api.docker("exec", "-d", *[part for key in env for part in ("-e", key)], server.container_id,
               build.NOTIFY, "-c", "/tmp/seaf/conf", "-l", "-", env={**os.environ, **env})
    deadline = time.monotonic() + 20
    query = f"SELECT COUNT(*) FROM information_schema.PROCESSLIST WHERE USER='{user}' AND DB='ccnet_db'".encode()
    while not (connections := int(db._admin(query))):
        require(time.monotonic() < deadline, "通知服务未连入本副本的 ccnet")
        time.sleep(.1)
    uuid, version = db._admin(b"SELECT @@server_uuid, VERSION()").decode().strip().split("\t")
    require(connections == 1 and str(UUID(uuid)) == uuid, "通知服务连接数或实例不符")
    return {"backend": "mysql", "dedicated": dedicated, "uuid": uuid, "version": version,
            "container": db.container_id, "image": api.docker("inspect", "--format", "{{.Image}}", db.container_id),
            "connections": connections}


def expected_cases(phase):
    def subscribe(actor):
        return {"name": "subscribe-" + actor, "actor": actor, "status": 404 if phase == "restart" else 200,
                "upgrade": 101}

    prior = {"restart": b"after resubscribe\n", "handoff": b"notification disabled\n", "verify": b"C takes over\n"}
    cases = [subscribe("owner"), subscribe("reader"), {"name": "control", "actors": ["owner", "reader"]}]
    if phase in prior:
        cases.append({"name": "read-back", "oid": probe.file_id(prior[phase])})
    for name, content, actors in probe.WRITES[phase]:
        if name == "disconnected":
            cases.append({"name": "disconnect-reader"})
        if name == "resubscribed":
            cases.extend([{**subscribe("reader"), "name": "subscribe-reader-again"},
                          {"name": "no-replay", "quiet_ms": 500}])
        cases.append({"name": name, "oid": probe.file_id(content), "actors": list(actors), "quiet_ms": 500})
    if phase == "verify":
        cases.append({"name": "no-replay", "quiet_ms": 500})
    return cases


def verify(payload, result, head, consumers):
    phase = payload["phase"]
    ports = result["ports"]
    pids = [result[k] for k in ("pid", "notification_pid", "desktop_pid")]
    require(result.keys() == {"pid", "phase", "backend", "peer_pid", "notification_pid", "desktop_pid",
                              "desktop_sha256", "notification_sha256", "notification_port", "core_port", "client",
                              "client_sha256", "python", "enabled", "ports", "before", "after", "window",
                              "issued", "cases", "commits"}
            and all(result[k] == v for k, v in payload.items()) and result["peer_pid"] == result["pid"]
            and len(set(pids)) == 3 and all(type(v) is int and v > 0 for v in pids)
            and result["notification_sha256"] == consumers["notification_sha256"]
            and result["desktop_sha256"] == consumers["desktop_sha256"]
            and result["notification_port"] == 8083 and result["core_port"] == 8082
            and result["client"] == dav.share.CLIENT and result["client_sha256"] == web.CLIENT_SHA
            and result["python"] == "3.10.12" and result["enabled"] is (phase != "restart")
            and len(set(ports)) == len(ports) == (3 if phase == "first" else 2)
            and all(type(v) is int and 0 < v < 65536 for v in ports),
            "通知服务、桌面、核心、客户端身份或连接归属不符")
    require(result["before"] == head and result["cases"] == expected_cases(phase)
            and result["issued"].keys() == {"owner", "reader"} and len(set(result["issued"].values())) == 2
            and all(re.fullmatch("[0-9a-f]{64}", item) for item in result["issued"].values()),
            "请求、起点或账号不符")
    start, end = result["window"]
    sql.in_window(start, (start, end))
    for row, (name, _, actors) in zip(result["commits"], probe.WRITES[phase], strict=True):
        previous, head = head, row["head"]
        require(re.fullmatch("[0-9a-f]{40}", head) and head != previous
                and row.keys() == {"name", "head", "window", "quiet_ms", "events"}
                and row["name"] == name and row["quiet_ms"] == 500
                and row["events"] == [{"actor": actor, "type": "repo-update", "repo_id": REPO, "commit_id": head}
                                      for actor in actors], "推送对象、库、提交、次数或观察窗口不符")
        sql.in_window(row["window"][0], (start, end))
        start = sql.in_window(row["window"][1], (row["window"][0], end))
    require(result["after"] == head, "末次发布与实际 master 不符")


def poll(server, db):
    if db is None:
        return server.run(PROBE, {"queries": sql.first.sqlite_queries()})
    return probe.token_fingerprints(sql.first.mysql_rows(db))


def settled(server, db, result):
    deadline = time.monotonic() + 30
    phase = result["phase"]
    body = probe.WRITES[phase if phase != "verify" else "handoff"][-1][1]
    while True:
        rows = poll(server, db)
        require(dav.target(rows, "Branch", REPO)[2:] == ["master", result["after"]], "实际业务分支不符")
        if ([r[2:] for r in rows["RepoSize"] if r[1] == REPO] == [[len(body), result["after"]]]
                and [r[2] for r in rows["RepoFileCount"] if r[1] == REPO] == [1]):
            return rows
        require(time.monotonic() < deadline, "库统计未收敛")
        time.sleep(.1)


def run_phase(api, backend, current, dest, rows, db, sql_dir, phase, factory, programs, consumers):
    original = factory is None or phase in ("handoff", "verify")
    instance = (api.CServer if original else factory)(current, db)
    instance.web_env.update(ENABLE_NOTIFICATION_SERVER=str(phase != "restart").lower(),
                            INNER_NOTIFICATION_SERVER_URL=probe.URL)
    with instance as server:
        process = web.identify(api, server, backend, db, original, programs, web.config(backend, "internal"))
        programs["config"] = server.evidence["config"]
        network(api, server.container_id, "none" if db is None else "container:" + db.container_id)
        cc.connect(api, server)
        for script in [*(HERE / (n + ".py") for n in SCRIPTS), Path(api.__file__).with_name("c_identity.py")]:
            api.docker("cp", script, f"{server.container_id}:/tmp/{script.name}")
        require(poll(server, db) == rows, "启动前后核心业务行不一致")
        with notification_db(api, server, db, sql_dir) as mysql:
            dependency = start_service(api, server, mysql, db is None)
            payload = {"pid": process["pid"], "backend": backend, "phase": phase}
            result = server.run(PROBE, payload, timeout=90)
            verify(payload, result, dav.target(rows, "Branch", REPO)[3], consumers)
            process.update(binary=server.evidence["binary"], socket=server.evidence["socket"],
                           notification_db=dependency, **{k: result[k] for k in (
                               "phase", "peer_pid", "notification_pid", "desktop_pid", "core_port", "notification_port",
                               "desktop_sha256", "notification_sha256", "python", "ports")})
            observed = settled(server, db, result)
            server.stop_and_export(dest)
        return result, process, observed


def run_copy(api, backend, root, dump, source, sql_dir, factory, programs, consumers):
    with cc.sandbox(api, dump) as db, TemporaryDirectory(prefix="notify-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        uuid = dav.base.restore(api, db, dump, source)
        require(db is None or uuid != source["mysql_uuid"], "复用了造数实例")
        rows, rest, counters = sql.stopped(api, current, db)
        storage = data.storage(api, current)
        require(storage == source["storage"] and not rows["RepoUserToken"], "未还原 v2 个人库")
        history, other = dav.seed_history(current, rows)
        report = {"input_sha256": api.digest([rows, rest, counters, storage]), "mysql_uuid": uuid,
                  "cases": [], "processes": [], "phases": {}}
        for phase in probe.PHASES:
            with dav.step(phase):
                dest = Path(tmp) / phase
                dest.mkdir()
                result, process, observed = run_phase(api, backend, current, dest, rows, db, sql_dir, phase,
                                                      factory, programs, consumers)
                for entry, (_, body, _) in zip(result["commits"], probe.WRITES[phase], strict=True):
                    dav.append(dest, history, entry["head"], body, entry["window"])
                    entry.update(**dav.commit_summary(history), oid=history.entries[0]["id"],
                                 size=history.size, count=len(history.entries))
                history.verify(dest, other)
                require(result["after"] == history.head, "停服后对象与最后提交不符")
                rows = dav.check_database(rows, counters, history, phase)
                if phase == "first":
                    issued = result["issued"]
                    for actor, user in (("owner", dav.share.OWNER), ("reader", dav.share.READER)):
                        sql.insert(rows, counters, "RepoUserToken", REPO, user, issued[actor])
                require(result["issued"] == issued, "重启或接管后同步授权发生变化")
                stopped, other_rows, keys = sql.stopped(api, dest, db)
                require(observed == rows == probe.token_fingerprints(stopped) and (other_rows, keys) == (rest, counters),
                        "核心业务表、同步授权、统计、自增主键或模式不符")
                previous, storage = storage, data.storage(api, dest)
                require(phase != "verify" or storage == previous, "原版重启校验改变了对象")
                report["processes"].append(process)
                report["cases"].extend({**c, "name": phase + "-" + c["name"], "phase": phase}
                                       for c in result["cases"])
                report["phases"][phase] = {**{k: result[k] for k in ("before", "after", "window", "commits", "enabled")},
                                           "storage": storage, "database_sha256": api.digest([rows, rest, counters])}
                current = dest
        return report


def check_dependencies(backend, copies):
    services, databases, containers = set(), set(), set()
    for copy in copies:
        for process in copy["processes"]:
            dependency = process["notification_db"]
            require(dependency["dedicated"] is (backend == "sqlite")
                    and (backend == "sqlite" or copy["mysql_uuid"] == dependency["uuid"]),
                    "通知服务未连入指定的 ccnet 实例")
            databases.add(dependency["uuid"])
            containers.add(dependency["container"])
            services.add(process["container"])
    count = len(copies) * (4 if backend == "sqlite" else 1)
    require(len(containers) == len(databases) == count and services.isdisjoint(containers),
            "通知与核心实例发生复用")


def run(api, backend, image, candidate=None, *, sql_dir=None):
    require(backend in ("sqlite", "mysql") and api.REVISION == build.hub.C == dav.share.REVISION
            and REPO == dav.REPO and probe.NAME == dav.probe.NAME, "后端、服务或 v2 写入目标不符")
    programs, copies = {}, []
    consumers = {"desktop": build.CLIENT, "notification": api.REVISION, "go": build.GO, "go_inputs": build.INPUTS,
                 "websocket": True, **build.artifacts(image)}
    with TemporaryDirectory(prefix="notification-v2-") as tmp:
        root = Path(tmp)
        dump, source = data.prepare(api, backend, root, "granted", sql_dir, record_uuid=True)
        source.update(snapshot="granted", v2_manifest=data.MANIFEST, storage=data.storage(api, root), repo=REPO)
        factories = [("C1", None), ("C2", None)]
        if candidate is not None:
            factories.append(("candidate", candidate))
        for name, factory in factories:
            with dav.step(f"{backend} {name}"):
                copies.append(run_copy(api, backend, root, dump, source, sql_dir, factory, programs, consumers))
                require(programs["image"] == image, "通知镜像不符")
                if len(copies) >= 2:
                    digest = cc.compare(api, copies, {"backend": backend, "container": None})
                    check_dependencies(backend, copies)
    return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": api.REVISION,
            "client": dav.share.CLIENT, "client_sha256": web.CLIENT_SHA, "programs": programs, "source": source,
            "consumers": consumers, "calls": len(copies[0]["cases"]), "cases": copies[0]["cases"], "sha256": digest,
            "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}


def main(argv=None):
    hub.run_live_suite(argv, __doc__, "live-notifications", run, hub.baseline, image_provider=build.checked_image)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(f"通知服务实测失败，{exc}")
    except subprocess.SubprocessError:
        sys.exit("通知服务实测失败，隔离进程异常")
