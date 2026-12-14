"""断网容器中的回环转发。仅观察原客户端发到本次核心和通知服务的请求。"""

from contextlib import closing
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import re
from select import select
import socket
from threading import Event, Thread
from urllib.parse import parse_qs, urlsplit

from live_notifications_probe import CORE, HOST, PORT, REPO, ProbeError, require


def owns_connection(pid, address, port):
    """查的是客户端的出站连接，不能用转发器的监听端代替。"""
    proc = Path("/proc") / str(pid)
    entries = set()
    for line in (proc / "net/tcp").read_text().splitlines()[1:]:
        row = line.split()
        if row[1:4] == [f"0100007F:{address[1]:04X}", f"0100007F:{port:04X}", "01"]:
            entries.add(f"socket:[{row[9]}]")
    for fd in (proc / "fd").iterdir():
        try:
            if os.readlink(fd) in entries:
                return address[0] == HOST
        except FileNotFoundError:
            continue
    return False


def route(path):
    """只允许固定的两个上游和本场景的库，报告中不保留 URL、查询字符串和头。"""
    url = urlsplit(path)
    require(not url.netloc and not url.scheme and not url.fragment, "回环代理路径异常")
    if url.path == "/notification/ping":
        return PORT, "/ping", "ping"
    if url.path == "/notification":
        return PORT, "/", "ws"
    require(url.path.startswith("/seafhttp/"), "桌面请求没有服务前缀")
    target = url.path.removeprefix("/seafhttp")
    if target in ("/protocol-version", "/repo/head-commits-multi/"):
        label = target.strip("/").split("/")[-1]
    else:
        prefix = "/repo/" + REPO + "/"
        require(target.startswith(prefix), "请求不属于目标库")
        label = target[len(prefix):].rstrip("/")
        if re.fullmatch("(commit|block)/[a-f0-9]{40}", label):
            label = label.partition("/")[0]
        require(label in ("permission-check", "commit", "commit/HEAD", "block", "fs-id-list", "check-fs",
                          "check-blocks", "pack-fs", "recv-fs", "quota-check", "jwt-token", "block-map"),
                "出现未知的同步接口")
    return CORE, path.removeprefix("/seafhttp"), label


def exact(sock, n):
    buf = bytearray()
    while len(buf) < n:
        piece = sock.recv(n - len(buf))
        if not piece:
            raise EOFError
        buf.extend(piece)
    return bytes(buf)


def forward_frame(source, dest, client, relay, link):
    # 原样转发，包括掩码、心跳和关闭帧。只解析本场景的短文本帧，永不输出订阅凭据。
    header = exact(source, 2)
    opcode, masked, length = header[0] & 15, bool(header[1] & 128), header[1] & 127
    require(header[0] & 240 == 128 and masked == client and length < 127, "WebSocket 帧格式不符")
    if length == 126:
        header += exact(source, 2)
        length = int.from_bytes(header[2:], "big")
    mask = exact(source, 4) if masked else b""
    data = exact(source, length)
    if opcode == 1:
        message = json.loads(bytes(b ^ mask[i % 4] for i, b in enumerate(data)) if client else data)
        content = message["content"]
        if client:
            repo, = content["repos"]
            require(message["type"] == "subscribe" and repo["id"] == REPO
                    and repo["jwt_token"] == relay.jwt, "订阅与本桌面申请的授权不符")
            link["subscriptions"] += 1
        else:
            require(message["type"] == "repo-update" and content["repo_id"] == REPO
                    and re.fullmatch("[0-9a-f]{40}", content["commit_id"]), "通知类型、库或提交不符")
            link["updates"].append(content["commit_id"])
    else:
        require(opcode in (8, 9, 10), "不支持的通知帧")
    dest.sendall(header + mask + data)


class Handler(BaseHTTPRequestHandler):
    rbufsize = 0
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def bridge(self, upstream, link):
        # 邻接的头和帧不能因 fileobject 预读丢失。
        downstream = self.connection
        relay = self.server
        upstream.sendall(b"GET / HTTP/1.1\r\n" + self.headers.as_bytes().replace(b"\n", b"\r\n"))
        reply = bytearray()
        while not reply.endswith(b"\r\n\r\n"):
            require(len(reply) < 4096, "通知服务升级响应过长")
            reply.extend(exact(upstream, 1))
        require(reply.startswith(b"HTTP/1.1 101 "), "原通知服务拒绝升级")
        downstream.sendall(reply)
        relay.connected.set()
        relay.links.append(link)
        while not relay.closed.is_set() and relay.online.is_set():
            for source in select([downstream, upstream], [], [], .1)[0]:
                client = source is downstream
                forward_frame(source, upstream if client else downstream, client, relay, link)

    def forward(self):
        relay = self.server
        self.close_connection = True
        src = self.client_address
        require(owns_connection(relay.pid, src, relay.server_port), "客户端连接与进程不符")
        port, path, label = route(self.path)
        if label == "ws":
            try:
                with socket.create_connection((HOST, PORT), timeout=5) as upstream:
                    self.bridge(upstream, {"port": src[1], "subscriptions": 0, "updates": []})
            finally:
                relay.connected.clear()
            return
        if label == "permission-check":
            args = parse_qs(urlsplit(path).query)
            require(args["client_id"] == [relay.device] and args["client_name"] == [relay.actor]
                    and args["op"] in (["upload"], ["download"]), "设备或操作归属不符")
            label = args["op"][0]
        if label not in ("protocol-version", "head-commits-multi", "ping"):
            require(self.headers.get("Seafile-Repo-Token") == relay.token, "桌面未使用本次签发的授权")
        require("Transfer-Encoding" not in self.headers, "出现分块请求")
        from sync_read_http import notification
        from zip_tasks_probe import clocks, window

        body = exact(self.connection, int(self.headers.get("Content-Length", 0)))
        begin = clocks()
        with closing(HTTPConnection(HOST, port, timeout=10)) as upstream:
            upstream.request(self.command, path, body or None, dict(self.headers))
            with upstream.getresponse() as reply:
                data = reply.read()
                if label == "jwt-token" and reply.status == 200:
                    notification(data, REPO, relay.actor + "@example.test", window(begin, clocks()))
                    relay.jwt = json.loads(data)["jwt_token"]
                relay.requests.append([src[1], self.command, label, reply.status])
                self.send_response_only(reply.status)
                for key, value in reply.getheaders():
                    if key.lower() not in ("connection", "content-length", "transfer-encoding"):
                        self.send_header(key, value)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

    def do_GET(self):
        try:
            self.forward()
        except (EOFError, ConnectionError):
            if not self.server.closed.is_set() and self.server.online.is_set():
                self.server.error = "桌面连接异常断开"
        except Exception as exc:
            self.server.error = str(exc) if isinstance(exc, ProbeError) else type(exc).__name__

    do_PUT = do_POST = do_GET


class Relay(ThreadingHTTPServer):
    def __init__(self, actor, device, pid, token, port):
        self.actor, self.device, self.pid, self.token = actor, device, pid, token
        self.requests, self.links, self.error, self.jwt = [], [], None, None
        self.online, self.closed, self.connected = Event(), Event(), Event()
        self.online.set()
        super().__init__((HOST, port), Handler)
        self.thread = Thread(target=self.serve_forever, args=(.05,), daemon=True)
        self.thread.start()

    def handle_error(self, *args):
        self.error = "回环代理运行异常"

    def verify_request(self, request, address):
        return self.online.is_set()

    def close(self):
        self.closed.set()
        self.shutdown()
        self.server_close()
        self.thread.join()
