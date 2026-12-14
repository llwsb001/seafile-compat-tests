"""在隔离的核心容器内启动原版 SeafDAV，用回环 HTTP 逐步核对读写与拒绝。"""

from base64 import b64encode
import configparser
from contextlib import closing
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import socket
import struct
import sys
from tempfile import TemporaryDirectory
import time
from urllib.parse import quote
from xml.etree import ElementTree

HOST, PORT, CORE_PORT = "127.0.0.1", 8080, 8082
PYTHON = "/usr/bin/python3"
CLIENT = "/opt/c-src/python/seafile/rpcclient.py"
DATA, CONF = "/tmp/seaf/seafile-data", "/tmp/seaf/conf"
PIPE = DATA + "/seafile.sock"
REPO = "d0e8d3ca-9855-4f51-a8dc-af711a6638d9"
NAME = "报表.txt"
ROOT = "/seafdav/"
LIBRARY = ROOT + "personal-" + REPO[:6] + "/"
RESOURCE = LIBRARY + quote(NAME)
# v2 granted 的两端原版实测都能列出七个普通库和两个共享子目录。
LIBRARIES = {ROOT, LIBRARY} | {ROOT + name + "/" for name in (
    "ancestor-596d65", "docs-daa1e7", "groups-2dc717", "near-39462f",
    "origin-f22077", "priority-8c8db9", "private-2526f1", "public-0abbbe",
)}
PHASES = ("first", "restart", "handoff", "verify")


class ProbeError(ValueError):
    """只传递固定诊断，响应、日志和异常原文不进入报告。"""


def require(condition, message):
    if not condition:
        raise ProbeError(message)


def content(phase):
    require(phase in PHASES, "未知阶段")
    return {"first": b"first DAV content\n", "restart": b"updated after restart\n",
            "handoff": b"continued by original C\n", "verify": b"continued by original C\n"}[phase]


def expected_cases(phase):
    current = content(phase)
    cases = []

    def step(name, method, status, actor="owner", body=None):
        case = {"name": name, "method": method, "actor": actor, "status": status}
        if body is not None:
            case.update(size=len(body), body_sha256=sha256(body).hexdigest())
        cases.append(case)

    step("libraries", "PROPFIND", 207)
    if phase == "first":
        step("create", "PUT", 201)
    elif phase != "verify":
        step("previous", "GET", 200, body=content(PHASES[PHASES.index(phase) - 1]))
        step("overwrite", "PUT", 204)
    step("listing", "PROPFIND", 207)
    step("owner-read", "GET", 200, body=current)
    step("reader-read", "GET", 200, "reader", current)
    if phase != "verify":
        step("reader-denied", "PUT", 403, "reader")
        step("after-denied", "GET", 200, body=current)
    return cases


def request(method, path, actor, body=None):
    # 仅使用 gen_permission_fixtures.py 的 v2 合成用户。HTTPConnection 不使用代理或跟随跳转。
    auth = b64encode(f"{actor}@example.test:fixture-password".encode()).decode("ascii")
    headers = {"Authorization": "Basic " + auth}
    if method == "PROPFIND":
        headers.update({"Depth": "1", "Content-Type": "application/xml"})
        body = b'<propfind xmlns="DAV:"><prop><resourcetype/></prop></propfind>'
    elif method == "PUT":
        headers["Content-Type"] = "application/octet-stream"
    with closing(HTTPConnection(HOST, PORT, timeout=10)) as conn:
        conn.request(method, path, body, headers)
        with conn.getresponse() as response:
            raw = response.read(65537)
            require(len(raw) <= 65536, "DAV 响应过大")
            return response.status, raw


def check_listing(raw, path):
    xml = ElementTree.fromstring(raw)
    require(xml.tag == "{DAV:}multistatus", "目录响应格式不符")
    entries = {}
    for item in xml.findall("{DAV:}response"):
        href = item.findtext("{DAV:}href")
        props = item.findall("{DAV:}propstat")
        require(href and href not in entries and len(props) == 1
                and props[0].findtext("{DAV:}status") == "HTTP/1.1 200 OK", "目录条目重复或属性失败")
        kind = props[0].find("{DAV:}prop/{DAV:}resourcetype")
        require(kind is not None and [node.tag for node in kind] in ([], ["{DAV:}collection"]),
                "目录资源类型不符")
        entries[href] = len(kind) == 1
    if path == ROOT:
        require(entries == dict.fromkeys(LIBRARIES, True), "库目录不符")
    else:
        require(entries == {LIBRARY: True, RESOURCE: False}, "中文文件目录不符")


def head(client):
    repo = client.get_repo(REPO)
    require(repo and repo.id == REPO and repo.name == "personal"
            and re.fullmatch("[0-9a-f]{40}", repo.head_cmmt_id), "库或分支不符")
    return repo.head_cmmt_id


def replay(phase, client):
    cases = expected_cases(phase)
    before = current = head(client)
    start = int(time.time())
    for case in cases:
        name, method, actor = case["name"], case["method"], case["actor"]
        path = {"libraries": ROOT, "listing": LIBRARY}.get(name, RESOURCE)
        write = name in ("create", "overwrite")
        body = content(phase) if write else b"denied" if method == "PUT" else None
        try:
            status, raw = request(method, path, actor, body)
            require(status == case["status"], f"HTTP {status}，预期 {case['status']}")
            if method == "PROPFIND":
                check_listing(raw, path)
            elif method == "GET":
                require(len(raw) == case["size"] and sha256(raw).hexdigest() == case["body_sha256"],
                        "读回正文不符")
            observed = head(client)
            require((observed != current) == write, "分支变化不符")
            current = observed
        except Exception as exc:
            reason = str(exc) if isinstance(exc, ProbeError) else type(exc).__name__
            raise ProbeError(name + " " + reason) from None
    return {"cases": cases, "before": before, "after": current, "window": [start, int(time.time())]}


def post_request(worker, req, environ, resp):
    """在真实 Gunicorn worker 内核对原版客户端保留的 Unix 连接，不记录 HTTP 内容。"""
    peers = []
    for fd in Path("/proc/self/fd").iterdir():
        if fd.is_socket():
            with socket.socket(fileno=os.dup(int(fd.name))) as sock:
                if sock.family == socket.AF_UNIX and sock.getpeername() == PIPE:
                    cred = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                    peers.append(struct.unpack("=3i", cred)[0])
    with Path("workers.jsonl").open("a") as stream:
        print(json.dumps([os.getppid(), os.getpid(), peers]), file=stream)


def serve():
    import seafobj
    from seafile import rpcclient
    from seahub import settings
    from seaserv import service
    from wsgidav.server import server_cli

    require(server_cli.__file__ == "/opt/consumer/seafdav/wsgidav/server/server_cli.py"
            and seafobj.__file__ == "/opt/consumer/seafobj/seafobj/__init__.py"
            and settings.__file__ == "/opt/consumer/seahub/seahub/settings.py"
            and service.seafile_pipe_path == PIPE and rpcclient.__file__ == CLIENT
            and not service.USE_GO_FILESERVER, "SeafDAV、对象库或原客户端路径不符")
    stores = {"commits": seafobj.commit_mgr, "fs": seafobj.fs_mgr, "blocks": seafobj.block_mgr}
    for kind, manager in stores.items():
        path = Path(DATA) / "storage" / kind
        require(Path(manager.obj_store.obj_dir).resolve() == path, "SeafDAV 对象目录不符")
    sys.argv = ["seafdav", "--server", "gunicorn", "--root", ".", "--host", HOST, "--port", str(PORT)]
    _, config = server_cli._init_config()
    app = server_cli.WsgiDAVApp(config)
    config["server_args"] = {"post_request": post_request}
    server_cli._run_gunicorn(app, config, "gunicorn")


def check_workers(workspace, master, pid, count):
    path = workspace / "workers.jsonl"
    deadline = time.monotonic() + 5
    while True:
        raw = path.read_text() if path.exists() else ""
        if raw.count("\n") >= count:
            break
        require(time.monotonic() < deadline, "缺少工作进程证据")
        time.sleep(.02)
    rows = [json.loads(line) for line in raw.splitlines()]
    worker = rows[0][1]
    require(type(worker) is int and worker > 0 and worker not in (master, pid)
            and rows == [[master, worker, [pid]]] * count,
            "DAV 工作进程或 RPC 对端不符")
    return worker


def run(payload):
    require(set(payload) == {"pid", "backend", "phase"} and type(payload["pid"]) is int
            and payload["pid"] > 0 and payload["backend"] in ("sqlite", "mysql")
            and payload["phase"] in PHASES, "实例参数不符")
    pid = payload["pid"]
    require(sys.executable == PYTHON and sys.version_info[:3] == (3, 10, 12)
            and os.environ["SEAFILE_CENTRAL_CONF_DIR"] == CONF
            and os.environ["SEAFILE_DATA_DIR"] == DATA and os.environ["CCNET_CONF_DIR"] == "/tmp/seaf/ccnet",
            "实例或解释器路径不符")
    config = configparser.ConfigParser()
    config.read(Path(CONF) / "seafile.conf")
    require(config["database"]["type"] == payload["backend"], "业务库后端不符")

    from c_identity import listeners
    from read_rpc_matrix import client_for
    from seahub_probe import await_listener, child

    require(listeners(Path("/proc") / str(pid), PIPE, CORE_PORT), "核心监听进程或回环端口不符")
    client = client_for(pid)
    require(client.check_permission(REPO, "owner@example.test") == "rw"
            and client.check_permission(REPO, "reader@example.test") == "r"
            and client.peer == pid, "合成用户权限或对端不符")
    with TemporaryDirectory(prefix="dav-", dir="/tmp") as tmp:
        workspace = Path(tmp)
        # 仅让 DAV 使用原版 RPC 和磁盘对象。账号由核心校验，无需连接 Seahub MySQL。
        env = {
            "PATH": os.defpath, "LD_LIBRARY_PATH": "/opt/seafile/lib", "PYTHONDONTWRITEBYTECODE": "1",
            "PYTHONPATH": "/opt/consumer/seafdav:/opt/consumer/seafobj:/opt/consumer/seahub:"
                          "/opt/consumer/seahub/thirdpart:/opt/consumer/davdeps:/opt/consumer/dav-hubdeps:"
                          "/opt/c-src/python:/opt/seafile-src/libsearpc",
            "SEAFILE_CENTRAL_CONF_DIR": CONF, "CCNET_CONF_DIR": "/tmp/seaf/ccnet",
            "SEAFILE_DATA_DIR": DATA, "SEAFILE_RPC_PIPE_PATH": DATA, "SEAHUB_LOG_DIR": tmp,
            "SEAFDAV_WORKERS": "1", "SITE_ROOT": "/", "SEAFILE_LOG_TO_STDOUT": "true",
        }
        with child([PYTHON, __file__, "--serve"], workspace, env) as dav:
            await_listener(dav, PORT, "SeafDAV")
            result = replay(payload["phase"], client)
            worker = check_workers(workspace, dav.pid, pid, len(result["cases"]))
            require(dav.poll() is None and client.peer == pid, "DAV 提前退出或对端变化")
            return {**payload, **result, "port": PORT, "core_port": CORE_PORT, "dav_pid": dav.pid,
                    "worker_pid": worker, "peer_pid": client.peer, "client": CLIENT,
                    "client_sha256": sha256(Path(CLIENT).read_bytes()).hexdigest(),
                    "python": ".".join(map(str, sys.version_info[:3]))}


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["--serve"]:
            serve()
        else:
            require(len(sys.argv) == 1, "入口参数不符")
            print(json.dumps(run(json.load(sys.stdin)), sort_keys=True))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, ProbeError) else type(exc).__name__)
