"""在本次核心的容器内检查原版通知服务、桌面进程和两个真实 WebSocket 连接。"""

from contextlib import closing, ExitStack
from hashlib import sha1, sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
from select import select
import sys
from tempfile import TemporaryDirectory
import time

HOST, PORT, CORE = "127.0.0.1", 8083, 8082
URL = f"http://{HOST}:{PORT}"
NOTIFY = "/opt/consumer/notification-server"
DESKTOP = "/opt/desktop/bin/seaf-daemon"
REPO = "d0e8d3ca-9855-4f51-a8dc-af711a6638d9"
NAME = "报表.txt"
ACTORS = ("owner", "reader")
PHASES = ("first", "restart", "handoff", "verify")
WRITES = {
    "first": (("create", b"", ACTORS), ("disconnected", b"while disconnected\n", ("owner",)),
              ("resubscribed", b"after resubscribe\n", ACTORS)),
    "restart": (("disabled", b"notification disabled\n", ()),),
    "handoff": (("continued", b"C takes over\n", ACTORS),),
    "verify": (),
}
QUIET_MS = 500


class ProbeError(ValueError):
    """只转述固定诊断，第三方库的原文或凭据不能进入输出。"""


def require(ok, message):
    if not ok:
        raise ProbeError(message)


def file_id(body):
    if not body:
        return "0" * 40
    obj = {"block_ids": [sha1(body).hexdigest()], "size": len(body), "type": 1, "version": 1}
    return sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def executable(pid, path):
    exe = Path("/proc") / str(pid) / "exe"
    require(os.readlink(exe) == path, "程序路径不符")
    return sha256(exe.read_bytes()).hexdigest()


def notification_pid():
    # 通知服务在本容器内独立启动，核对监听 socket 的 inode 和进程，不能只相信 ping。
    procs = []
    for pid in Path("/proc").glob("[0-9]*"):
        try:
            if os.readlink(pid / "exe") == NOTIFY:
                procs.append(pid)
        except FileNotFoundError:
            pass
    require(len(procs) == 1, "通知服务进程数量不符")
    proc, = procs
    sockets = set()
    for link in (proc / "fd").iterdir():
        try:
            sockets.add(os.readlink(link))
        except FileNotFoundError:
            pass
    bound = [row[1] for kind in ("tcp", "tcp6") for line in (proc / "net" / kind).read_text().splitlines()[1:]
             if (row := line.split())[3] == "0A" and f"socket:[{row[9]}]" in sockets]
    require(bound == [f"0100007F:{PORT:04X}"], "通知服务未独占预期回环端口")
    with closing(HTTPConnection(HOST, PORT, timeout=5)) as conn:
        conn.request("GET", "/ping")
        with conn.getresponse() as response:
            require(response.status == 200 and response.read() == b'{"ret": "pong"}\n', "ping 响应不符")
    return int(proc.name)


def desktop(stack, root):
    from c_identity import listeners
    from seahub_probe import child

    conf, store, work = root / "ccnet", root / "data", root / "work"
    for path in (conf / "logs", store, work):
        path.mkdir(parents=True)
    # 桌面端只验证可执行产物和本地 RPC，不让它访问核心库或继承服务的环境变量。
    command = [DESKTOP, "-c", conf, "-d", store, "-w", work]
    env = {"HOME": str(root), "PATH": os.defpath, "LD_LIBRARY_PATH": "/opt/desktop/lib:/opt/seafile/lib"}
    daemon = stack.enter_context(child(command, root, env))
    proc, pipe = Path("/proc") / str(daemon.pid), store / "seafile.sock"
    # 与其他真实消费者采用相同的启动上限。等待期间不执行核心写入。
    deadline = time.monotonic() + 45
    while not pipe.is_socket() or not listeners(proc, pipe, None):
        if (code := daemon.poll()) is not None:
            raise ProbeError(f"桌面 daemon 提前退出，状态 {code}")
        require(time.monotonic() < deadline, "桌面 daemon 的独立 RPC 监听在 45 秒内未就绪")
        time.sleep(.05)
    require("#define COMPILE_LINUX_WS 1" in Path("/opt/desktop-src/config.h").read_text().splitlines()
            and "/libwebsockets.so.16" in (proc / "maps").read_text(), "未启用或加载 WebSocket")
    return daemon


def handshake(ws):
    """通知服务没有订阅应答。用同一连接上后发的 ping 等待服务处理完此前的订阅。"""
    from websocket import ABNF

    nonce = os.urandom(12)
    ws.ping(nonce)
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        op, raw = ws.recv_data(control_frame=True)
        if op != ABNF.OPCODE_PING:
            require(op == ABNF.OPCODE_PONG and raw == nonce, "订阅未完成或收到非预期帧")
            return
    raise ProbeError("WebSocket 心跳超时")


def quiet(peers):
    from websocket import ABNF

    # 严格观察整个时间窗，原版每秒发送一次 ping，必须回 pong，不能将它误判为业务消息。
    deadline = time.monotonic() + QUIET_MS / 1000
    while (remaining := deadline - time.monotonic()) > 0:
        for ws in select(list(peers.values()), [], [], remaining)[0]:
            op, _ = ws.recv_data(control_frame=True)
            require(op == ABNF.OPCODE_PING, "静默期出现额外通知、断连或延迟帧")
    for ws in peers.values():
        handshake(ws)


def receive(ws, expected):
    from websocket import ABNF

    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        op, raw = ws.recv_data(control_frame=True)
        if op != ABNF.OPCODE_PING:
            require(op == ABNF.OPCODE_TEXT and raw == json.dumps(expected, separators=(",", ":")).encode() + b"\n",
                    "WebSocket 帧类型、库、提交或正文不符")
            return json.loads(raw)
    raise ProbeError("等待实际推送超时")


def control_token(**claims):
    """仅用于通知关闭时的订阅和独立存活对照，仅签发本容器合成身份，原文不出进程。"""
    import hmac
    from sync_read_http import base64url, compact

    header = base64url(compact({"alg": "HS256", "typ": "JWT"}))
    body = base64url(compact({"exp": int(time.time()) + 60, **claims}))
    data = header + b"." + body
    signature = hmac.digest(os.environ["JWT_PRIVATE_KEY"].encode(), data, "sha256")
    return (data + b"." + base64url(signature)).decode()


def control(peers):
    # 关闭核心推送后仍须证明两个订阅均能接收通知。对照消息类型与核心的 repo-update 分开。
    event = {"type": "comment-update", "content": {"repo_id": REPO, "type": "test"}}
    with closing(HTTPConnection(HOST, PORT, timeout=5)) as conn:
        conn.request("POST", "/events", json.dumps(event).encode(), {"Authorization": "Token " + control_token()})
        with conn.getresponse() as response:
            require(response.status == 200 and response.read() == b"", "通知服务未接受存活对照")
    for ws in peers.values():
        receive(ws, event)


def subscribe(stack, client, actor, enabled, cases, issued, ports):
    from sync_read_http import notification
    from websocket import create_connection
    from zip_tasks_probe import clocks, window

    user = actor + "@example.test"
    row, = client.seafile_list_repo_tokens_by_email(user)
    require(row.repo_id == REPO and row.email == user, "合成用户的库授权不符")
    token = row.token
    require(re.fullmatch("[0-9a-f]{40}", token), "未取得合成用户的同步授权")
    fingerprint = sha256(token.encode()).hexdigest()
    require(issued.setdefault(actor, fingerprint) == fingerprint, "重连过程中同步授权变化")
    with closing(HTTPConnection(HOST, CORE, timeout=5)) as conn:
        start = clocks()
        conn.request("GET", f"/repo/{REPO}/jwt-token", headers={"Seafile-Repo-Token": token})
        with conn.getresponse() as response:
            body, status = response.read(), response.status
        span = window(start, clocks())
    if enabled:
        require(status == 200, "开启通知时未签发订阅授权")
        notification(body, REPO, user, span)
        credential = json.loads(body)["jwt_token"]
    else:
        require(status == 404 and body == b"", "关闭通知后核心仍在签发")
        credential = control_token(repo_id=REPO, username=user)
    ws = stack.enter_context(closing(create_connection(f"ws://{HOST}:{PORT}/", timeout=5, http_no_proxy=[HOST])))
    local = ws.sock.getsockname()
    require(ws.getstatus() == 101 and ws.sock.getpeername() == (HOST, PORT)
            and local[0] == HOST and local[1] not in ports, "握手、回环连接或重连端口不符")
    ports.append(local[1])
    ws.send(json.dumps({"type": "subscribe", "content": {"repos": [{"id": REPO, "jwt_token": credential}]}}))
    handshake(ws)
    cases.append({"name": "subscribe-" + actor + ("-again" if len(ports) > 2 else ""),
                  "status": status, "upgrade": 101, "actor": actor})
    return ws


def publish(client, peers, previous, name, content, actors, root):
    from seafdav_probe import head
    from zip_tasks_probe import clocks, window

    owner = "owner@example.test"
    start = clocks()
    if not content:
        require(client.seafile_post_empty_file(REPO, "/", NAME, owner) == 0, "空文件写入失败")
    else:
        path = root / name
        path.write_bytes(content)
        require(client.seafile_put_file(REPO, str(path), "/", NAME, owner, previous) == file_id(content),
                "写入的文件 ID 不符")
    current = head(client)
    require(current != previous and client.seafile_get_file_id_by_path(REPO, "/" + NAME) == file_id(content),
            "发布后的分支或文件不符")
    events = []
    for actor in actors:
        message = receive(peers[actor], {"type": "repo-update", "content": {"repo_id": REPO, "commit_id": current}})
        events.append({"actor": actor, "type": message["type"], **message["content"]})
    quiet(peers)
    return {"name": name, "head": current, "window": window(start, clocks()), "events": events, "quiet_ms": QUIET_MS}


def run(payload):
    import websocket
    from c_identity import listeners
    from read_rpc_matrix import CLIENT, client_for
    from seafdav_probe import PIPE, head
    from zip_tasks_probe import clocks, window

    phase, pid = payload["phase"], payload["pid"]
    enabled = phase != "restart"
    require(phase in PHASES and type(pid) is int and pid > 0 and payload["backend"] in ("sqlite", "mysql")
            and os.environ["ENABLE_NOTIFICATION_SERVER"] == str(enabled).lower()
            and os.environ["INNER_NOTIFICATION_SERVER_URL"] == URL
            and re.fullmatch("[0-9a-f]{64}", os.environ["JWT_PRIVATE_KEY"])
            and websocket.__version__ == "1.2.3" and sys.executable == "/usr/bin/python3",
            "测试进程、WebSocket 版本或临时配置不符")
    notify = notification_pid()
    require(listeners(Path("/proc") / str(pid), PIPE, CORE), "核心监听或 RPC 归属不符")
    client = client_for(pid)
    require(client.check_permission(REPO, "owner@example.test") == "rw"
            and client.check_permission(REPO, "reader@example.test") == "r", "v2 合成账号权限不符")
    before = current = head(client)
    cases, issued, ports, commits = [], {}, [], []
    with TemporaryDirectory(prefix="sync-", dir="/tmp") as tmp, ExitStack() as stack:
        root = Path(tmp)
        daemon = desktop(stack, root)
        start = clocks()
        if phase == "first":
            for actor in ACTORS:
                token = client.seafile_generate_repo_token(REPO, actor + "@example.test")
                issued[actor] = sha256(token.encode()).hexdigest()
        peers = {a: subscribe(stack, client, a, enabled, cases, issued, ports) for a in ACTORS}
        control(peers)
        cases.append({"name": "control", "actors": list(peers)})
        if phase != "first":
            prior = WRITES[PHASES[PHASES.index(phase) - 1]][-1][1]
            require(client.seafile_get_file_id_by_path(REPO, "/" + NAME) == file_id(prior), "重启回读文件不符")
            cases.append({"name": "read-back", "oid": file_id(prior)})
        for name, content, actors in WRITES[phase]:
            if name == "disconnected":
                reader = peers.pop("reader")
                reader.close()
                require(not reader.connected and reader.sock is None, "读者连接未关闭")
                cases.append({"name": "disconnect-reader"})
            elif name == "resubscribed":
                peers["reader"] = subscribe(stack, client, "reader", enabled, cases, issued, ports)
                quiet(peers)
                cases.append({"name": "no-replay", "quiet_ms": QUIET_MS})
            commit = publish(client, peers, current, name, content, actors, root)
            commits.append(commit)
            current = commit["head"]
            cases.append({"name": name, "actors": [e["actor"] for e in commit["events"]],
                          "quiet_ms": QUIET_MS, "oid": file_id(content)})
        if phase == "verify":
            quiet(peers)
            cases.append({"name": "no-replay", "quiet_ms": QUIET_MS})
        require(head(client) == current and client.peer == pid and daemon.poll() is None
                and notification_pid() == notify, "进程提前退出或分支变化")
        return {**payload, "client": CLIENT, "client_sha256": sha256(Path(CLIENT).read_bytes()).hexdigest(),
                "python": ".".join(map(str, sys.version_info[:3])), "peer_pid": client.peer, "core_port": CORE,
                "notification_pid": notify, "notification_port": PORT, "notification_sha256": executable(notify, NOTIFY),
                "desktop_pid": daemon.pid, "desktop_sha256": executable(daemon.pid, DESKTOP),
                "before": before, "after": current, "window": window(start, clocks()), "enabled": enabled,
                "commits": commits, "cases": cases, "issued": issued, "ports": ports}


def token_fingerprints(rows):
    for table, index in (("RepoUserToken", 3), ("RepoTokenPeerInfo", 1)):
        for row in rows[table]:
            if row[index] is not None:
                row[index] = sha256(row[index].encode()).hexdigest()
    return rows


def sqlite_rows(queries):
    from first_file_probe import sqlite_rows as read

    # 在线检查只让摘要离开临时核心容器。
    return token_fingerprints({table: list(map(list, rows)) for table, rows in read(queries).items()})


if __name__ == "__main__":
    try:
        payload = json.load(sys.stdin)
        result = sqlite_rows(payload["queries"]) if payload.keys() == {"queries"} else run(payload)
        print(json.dumps(result, sort_keys=True))
    except Exception as exc:
        import traceback
        trace = traceback.extract_tb(exc.__traceback__)
        line = next(frame.lineno for frame in reversed(trace) if frame.filename == __file__ and frame.name != "require")
        reason = str(exc) if isinstance(exc, ProbeError) else type(exc).__name__
        sys.exit(f"通知探针第 {line} 行，{reason}")
