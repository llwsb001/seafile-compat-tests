"""在单个隔离实例中用锁定的 Seahub 登录并回放 v2 目录 API。"""

from collections import Counter
import configparser
from contextlib import closing, contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import urlencode

HOST = "127.0.0.1"
HUB_PORT = 8000
REDIS_PORT = 6379
PYTHON = "/opt/consumer/venv/bin/python"
HUB = "/opt/consumer/seahub"
DATA = "/tmp/seaf/seafile-data"
CONF = "/tmp/seaf/conf"
CLIENT = "/opt/c-src/python/seafile/rpcclient.py"
ACTORS = ("owner", "reader", "member", "guest")
ORIGIN = "f2207773-8420-47d0-8f7c-dd8d7aeb1ea9"
ROOT_ID = "fba017ac82c007510a4dbd3436063c5e9e978675"
DOCS_ID = "22f820445459a631a8f055a9d97113e5db9fba3c"
NEAR_ID = "ac86bc1bc796bd5db90f8b6ce6a1c14a1c3de07e"
EMPTY = "0" * 40


class ProbeError(ValueError):
    """仅允许固定诊断和用例名，禁用请求、响应和异常原文。"""


def require(condition, message):
    if not condition:
        raise ProbeError(message)


def expected_cases(snapshot):
    require(snapshot in ("granted", "revoked"), "未知快照")
    cases = []
    for actor in ACTORS:
        cases.append({"name": "login-" + actor, "method": "login", "actor": actor, "status": 200})

    def directory(actor, label, repo, permission, path="/", oid=EMPTY, entries=()):
        case = {"name": actor + "-" + label, "method": "directory", "actor": actor, "repo": repo, "path": path}
        if permission is None:
            case.update(status=403, error_msg="Permission denied.")
        else:
            case.update(status=200, oid=oid, dir_perm=permission, entries=[
                {"type": "dir", "name": name, "id": key, "mtime": 1795611398, "permission": permission}
                for name, key in entries
            ])
        cases.append(case)

    # 冻结 v2 的 FS 对象按名称倒序存储，Seahub 对目录按名称升序返回。
    root = (("docs", DOCS_ID), ("docset", EMPTY))
    docs = (("near", NEAR_ID),)
    directory("owner", "root", ORIGIN, "rw", "/", ROOT_ID, root)
    directory("owner", "docs", ORIGIN, "rw", "/docs/", DOCS_ID, docs)
    directory("guest", "root", ORIGIN, "r", "/", ROOT_ID, root)
    directory("reader", "origin", ORIGIN, None)
    directory("reader", "virtual", "daa1e795-8e28-439a-956c-ee6eb953ae57", "r", "/", DOCS_ID, docs)
    directory("reader", "sibling", "d06e2808-4117-4678-b577-a87d60486786", None)
    directory("guest", "private", "2526f1ca-635b-4eb4-baf3-0db7fc20ff77", None)
    directory("guest", "public", "0abbbe55-c591-46ff-9d59-b79035a6aed8", "r")
    directory("reader", "priority", "8c8db9f5-a99a-46ef-b18a-917249dbaccb", "r")
    granted = snapshot == "granted"
    directory("member", "group", "2dc71703-f10e-4d15-ad38-42b7572d97b4", "rw" if granted else None)
    directory("member", "ancestor", "596d6516-9c92-4106-8ff1-1ef808f62be4", "r" if granted else None)
    directory("reader", "personal", "d0e8d3ca-9855-4f51-a8dc-af711a6638d9", "r" if granted else None)
    # 账号页还会走服务端的个人配额和用量入口，单独放在浏览之后核对。
    for actor in ACTORS:
        cases.append({"name": "account-" + actor, "method": "account", "actor": actor, "status": 200,
                      "is_staff": actor == "owner", "total": -2, "usage": 0, "space_usage": "0%"})
    return cases


def request(path, *, fields=None, token=None):
    # 固定连接回环地址。HTTPConnection 不使用环境代理，也不跟随重定向。
    headers = {"Accept": "application/json"}
    if token is not None:
        headers["Authorization"] = "Token " + token
    body = None
    if fields is not None:
        headers["Content-Type"] = "application/x-www-form-urlencoded"
        body = urlencode(fields).encode()
    with closing(HTTPConnection(HOST, HUB_PORT, timeout=10)) as conn:
        conn.request("POST" if body else "GET", path, body, headers)
        with conn.getresponse() as response:
            require(response.headers.get_content_type() == "application/json",
                    f"HTTP {response.status} 响应类型不符")
            return (response.status, json.loads(response.read()), response.getheader("oid"),
                    response.getheader("dir_perm"))


def accounts(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as conn:
        require(conn.execute("SELECT COUNT(*) FROM api2_tokenv2").fetchone() == (0,), "产生了意外的设备凭据")
        return [row[0] for row in conn.execute("SELECT user FROM api2_token ORDER BY user")]


def login(actor, tokens):
    email = actor + "@example.test"
    # 仅限 scripts/gen_permission_fixtures.py 生成的 v2 合成用户。
    status, result, _, _ = request("/api2/auth-token/", fields={
        "username": email, "password": "fixture-password",
    })
    require(status == 200 and set(result) == {"token"} and re.fullmatch("[a-f0-9]{40}", result["token"])
            and result["token"] not in tokens.values(), "登录结果不符")
    tokens[actor] = result["token"]


def replay(snapshot, database):
    cases = expected_cases(snapshot)
    require(not accounts(database), "Seahub 已有登录记录")
    tokens = {}
    counts = Counter()
    for case in cases:
        actor, method = case["actor"], case["method"]
        email = actor + "@example.test"
        try:
            if method == "login":
                login(actor, tokens)
            elif method == "account":
                status, result, _, _ = request("/api2/account/info/", token=tokens[actor])
                require(status == 200 and result["email"] == email and result["is_staff"] is case["is_staff"],
                        "当前用户身份不符")
                require(all(type(result[key]) is int and result[key] == case[key] for key in ("total", "usage"))
                        and result["space_usage"] == case["space_usage"], "账号配额和用量不符")
            else:
                path = f"/api2/repos/{case['repo']}/dir/?" + urlencode({"p": case["path"]})
                status, result, oid, permission = request(path, token=tokens[actor])
                require(status == case["status"], "目录状态不符")
                if status == 403:
                    require(oid is None and permission is None and result == {"error_msg": case["error_msg"]},
                            "目录拒绝结果不符")
                    counts["denied"] += 1
                else:
                    require((oid, permission) == (case["oid"], case["dir_perm"]), "目录 ID 或权限不符")
                    require(result == case["entries"] and all(type(row["mtime"]) is int for row in result),
                            "目录条目不符")
                    counts["allowed"] += 1
            counts[method] += 1
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ProbeError) else type(exc).__name__
            raise ProbeError(case["name"] + " " + reason) from None
    users = accounts(database)
    require(users == sorted(actor + "@example.test" for actor in ACTORS), "登录记录与合成用户不符")
    # 仅回传已经逐项验证的语义，真实凭据和完整账号响应始终留在本进程内。
    return {"cases": cases, "counts": dict(counts), "effects": {"accounts": len(set(users)), "credentials": len(users)}}


def serve(pid, *, setup=None):
    """在实际提供 HTTP 的 Django 进程中检查客户端和 socket，使用独立 SQLite。"""
    import django
    from django.conf import settings
    from django.core.management import call_command
    from read_rpc_matrix import client_for
    from seafile import rpcclient
    from seaserv import service

    django.setup()
    database = settings.DATABASES["default"]
    require(database["ENGINE"] == "django.db.backends.sqlite3"
            and database["NAME"] == str(Path.cwd() / "seahub.db"), "Seahub 数据库未隔离")
    require(settings.CACHES["default"]["LOCATION"] == f"redis://{HOST}:{REDIS_PORT}", "缓存地址不符")
    require(service.seafile_pipe_path == DATA + "/seafile.sock" and rpcclient.__file__ == CLIENT, "原版客户端不符")
    client = client_for(pid)
    require(client.check_permission(ORIGIN, "owner@example.test") == "rw" and client.peer == pid, "RPC 未连接到指定进程")
    call_command("migrate", run_syncdb=True, interactive=False, verbosity=0)
    if setup is not None:
        setup(settings)
    Path("identity.json").write_text(json.dumps({
        "hub_pid": os.getpid(), "peer_pid": client.peer, "client": rpcclient.__file__,
        "python": ".".join(map(str, sys.version_info[:3])),
    }))
    call_command("runserver", f"{HOST}:{HUB_PORT}", use_reloader=False, use_threading=False)


@contextmanager
def child(command, workspace, env):
    with subprocess.Popen(command, env=env, cwd=workspace, stdin=subprocess.DEVNULL,
                          stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def await_listener(process, port, name):
    # 只接受新建子进程在回环地址拥有的监听套接字，避免误用先前的服务。
    root = Path("/proc") / str(process.pid)
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        require(process.poll() is None, name + " 提前退出")
        for line in (root / "net/tcp").read_text().splitlines()[1:]:
            row = line.split()
            if row[1] == f"0100007F:{port:04X}" and row[3] == "0A":
                for link in (root / "fd").iterdir():
                    try:
                        if os.readlink(link) == f"socket:[{row[9]}]":
                            return
                    except FileNotFoundError:
                        pass
        time.sleep(0.1)
    raise ProbeError(name + " 未就绪")


@contextmanager
def session(pid, backend, *, observer="", script=__file__):
    """一次回放独占的 Django、Redis 和工作目录，退出时一同回收。"""
    import redis

    require(type(pid) is int and pid > 0 and backend in ("sqlite", "mysql"), "服务实例参数不符")
    require(sys.version_info[:3] == (3, 12, 12) and sys.executable == PYTHON, "解释器不符")
    require(os.environ["SEAFILE_CENTRAL_CONF_DIR"] == CONF and os.environ["SEAFILE_DATA_DIR"] == DATA
            and os.environ["CCNET_CONF_DIR"] == "/tmp/seaf/ccnet", "实例路径不符")
    config = configparser.ConfigParser()
    config.read(Path(CONF) / "seafile.conf")
    require(config["database"]["type"] == backend and not (Path(CONF) / "seahub_settings.py").exists(),
            "业务后端或 Seahub 配置不符")
    with TemporaryDirectory(prefix="hub-", dir="/tmp") as tmp:
        workspace = Path(tmp)
        database = workspace / "seahub.db"
        (workspace / "seahub_settings.py").write_text(
            f'DATABASES = {{"default": {{"ENGINE": "django.db.backends.sqlite3", "NAME": {str(database)!r}}}}}\n'
            f'ALLOWED_HOSTS = ["{HOST}"]\n{observer}'
        )
        env = {**os.environ, "SEAFILE_RPC_PIPE_PATH": DATA, "SEAHUB_LOG_DIR": tmp, "SITE_ROOT": "/",
               "DJANGO_SETTINGS_MODULE": "seahub.settings", "SEAFILE_LOG_TO_STDOUT": "true",
               "CACHE_PROVIDER": "redis", "REDIS_HOST": HOST, "REDIS_PORT": str(REDIS_PORT),
               "PYTHONPATH": f"/opt/c-src/python:/opt/seafile-src/libsearpc:{tmp}:{HUB}:{HUB}/thirdpart"}
        redis_args = ["redis-server", "--bind", HOST, "--port", str(REDIS_PORT), "--save", "", "--appendonly", "no"]
        with child(redis_args, workspace, env) as cache, redis.Redis(host=HOST, port=REDIS_PORT, socket_timeout=3) as r:
            await_listener(cache, REDIS_PORT, "Redis")
            require(r.ping() and r.dbsize() == 0, "Redis 初始状态不符")
            with child([PYTHON, script, "--serve", str(pid)], workspace, env) as hub:
                await_listener(hub, HUB_PORT, "Seahub")
                identity = json.loads((workspace / "identity.json").read_text())
                require(identity["hub_pid"] == hub.pid and identity["peer_pid"] == pid, "进程不符")
                require(request("/api2/ping/")[:2] == (200, "pong"), "Seahub 未就绪")
                yield {"backend": backend, "pid": pid, "redis_pid": cache.pid, **identity}, database
                require(hub.poll() is None and cache.poll() is None and r.dbsize() > 0, "Seahub 或独立缓存异常")


def run(payload, *, live_download=False):
    snapshot = payload["snapshot"]
    require(snapshot in ("granted", "revoked"), "服务实例参数不符")
    scenario = replay
    observer = ""
    if live_download:
        from seahub_live_download_probe import replay as scenario
        observer = "from seahub_live_download_probe import observe_callbacks\nobserve_callbacks()\n"
    with session(payload["pid"], payload["backend"], observer=observer) as (identity, database):
        return {"snapshot": snapshot, **identity, **scenario(snapshot, database)}


if __name__ == "__main__":
    try:
        if len(sys.argv) == 1:
            # server.run 默认使用系统 Python，保留原 stdin 交给锁定的 v7 环境。
            os.execvp("uv", ["uv", "run", "--offline", "--no-project", "--python", PYTHON,
                             "python", __file__, "--probe"])
        elif sys.argv[1] == "--serve":
            serve(int(sys.argv[2]))
        else:
            require(sys.argv[1:] == ["--probe"], "入口参数不符")
            print(json.dumps(run(json.load(sys.stdin)), sort_keys=True))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, ProbeError) else type(exc).__name__)
