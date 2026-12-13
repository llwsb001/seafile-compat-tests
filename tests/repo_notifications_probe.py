"""容器内只在回环地址接收库更新。控制走单独的 Unix socket，凭据不出进程。"""

import base64
import ctypes
import hashlib
import hmac
import json
import os
import re
from select import select
import socket
import sys
import time

ADDRESS = ("127.0.0.1", 18087)
CONTROL = "/tmp/repo-notifications-control.sock"
QUIET_MS = 300
TIMEOUT = 5
C_TIME = ctypes.CDLL(None).time
C_TIME.argtypes = [ctypes.c_void_p]
C_TIME.restype = ctypes.c_long


class ProbeError(Exception):
    """只允许固定诊断及次数，不拼入请求、环境变量或解码异常。"""


def require(condition, message):
    if not condition:
        raise ProbeError(message)


def reason(exc):
    return str(exc) if isinstance(exc, ProbeError) else type(exc).__name__


def clocks():
    # 整秒边界处 glibc 的 time(NULL) 与高精度时钟可能相差一个滴答。
    return C_TIME(None), time.time_ns() // 1_000_000_000


def compact(value):
    return json.dumps(value, separators=(",", ":")).encode()


def segment(value):
    raw = base64.urlsafe_b64decode(value + b"=" * (-len(value) % 4))
    require(base64.urlsafe_b64encode(raw).rstrip(b"=") == value, "通知编码不符")
    return raw


def verify_auth(auth, key, started, received):
    require(auth.startswith(b"Token "), "通知授权方式不符")
    header, payload, signature = auth[6:].split(b".")
    expected = hmac.digest(key, header + b"." + payload, "sha256")
    require(hmac.compare_digest(segment(signature), expected), "通知签名不符")
    raw = segment(header)
    meta = json.loads(raw)
    require(meta == {"alg": "HS256", "typ": "JWT"} and compact(meta) == raw, "通知签名头不符")
    raw = segment(payload)
    exp = json.loads(raw)["exp"]
    require(type(exp) is int and raw == compact({"exp": exp}), "通知声明不符")
    issued = exp - 300
    require(started <= issued <= received < exp, "通知有效期不符")
    return issued


def read_event(stream, key, started, status):
    require(stream.readline(2048) == b"POST /notify/events HTTP/1.1\r\n", "通知方法或路径不符")
    headers = {}
    while True:
        line = stream.readline(8192)
        if line == b"\r\n":
            break
        name, separator, value = line[:-2].partition(b": ")
        name = name.lower()
        require(line.endswith(b"\r\n") and separator and name not in headers and len(headers) < 6,
                "通知请求头格式或数量不符")
        headers[name] = value
    auth = headers.pop(b"authorization", b"")
    size = headers.pop(b"content-length", b"")
    require(headers == {b"host": b"127.0.0.1:18087", b"accept": b"*/*", b"user-agent": b"Seafile Server",
                        b"content-type": b"application/json"}, "通知请求头不符")
    require(re.fullmatch(rb"[1-9][0-9]{0,3}", size), "通知长度不符")
    body = stream.read(int(size))
    received = max(clocks())
    require(len(body) == int(size), "通知正文不完整")
    issued = verify_auth(auth, key, started, received)
    content = json.loads(body)["content"]
    repo, commit = content["repo_id"], content["commit_id"]
    require(re.fullmatch("[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", repo)
            and re.fullmatch("[0-9a-f]{40}", commit), "通知库或提交标识不符")
    expected = {"type": "repo-update", "content": {"repo_id": repo, "commit_id": commit}}
    require(body == compact(expected), "通知 JSON 字节不符")
    return {"repo_id": repo, "commit_id": commit, "type": "repo-update", "method": "POST",
            "path": "/notify/events", "user_agent": "Seafile Server", "content_type": "application/json",
            "compact": True, "body_sha256": hashlib.sha256(body).hexdigest(), "hs256": True,
            "exp_only": True, "ttl_seconds": 300, "clock_checked": True, "issued": issued,
            "received": received, "status": status}


class Receiver:
    def __init__(self, listener):
        flag = os.environ.get("ENABLE_NOTIFICATION_SERVER")
        key = os.environ.get("JWT_PRIVATE_KEY", "")
        require(flag in ("true", "false") and re.fullmatch("[0-9a-f]{64}", key)
                and os.environ.get("INNER_NOTIFICATION_SERVER_URL") == "http://127.0.0.1:18087/notify",
                "通知测试环境不符")
        self.enabled = flag == "true"
        self.key = key.encode()
        self.listener = listener
        self.started = None
        self.events = []
        self.failure = None

    def receive(self):
        conn, _ = self.listener.accept()
        with conn:
            conn.settimeout(2)
            try:
                require(self.started is not None and self.enabled, "收到步骤外或已禁用的通知")
                with conn.makefile("rb") as stream:
                    event = read_event(stream, self.key, self.started, self.status)
                status = b"200 OK" if self.status == 200 else b"503 Service Unavailable"
                conn.sendall(b"HTTP/1.1 " + status + b"\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
                self.events.append(event)
            except Exception as exc:
                # 错误一直保留，不能因下一次 begin 清空记录而漏报。
                self.failure = self.failure or reason(exc)

    def wait(self, expect):
        deadline = time.monotonic() + TIMEOUT
        while len(self.events) < expect:
            remaining = deadline - time.monotonic()
            require(remaining > 0 and select([self.listener], [], [], remaining)[0],
                    f"等待通知超时，期望 {expect}，收到 {len(self.events)}")
            self.receive()
            require(not self.failure, self.failure)
        require(len(self.events) == expect, f"通知多发，期望 {expect}，收到 {len(self.events)}")
        # 期望为零和接收方拒绝时也要观察完整静默期。
        if select([self.listener], [], [], QUIET_MS / 1000)[0]:
            self.receive()
            raise ProbeError(self.failure or "静默期收到额外通知")

    def command(self, request):
        action = request["action"]
        require(not self.failure, self.failure)
        if action == "begin":
            require(self.started is None and not self.events, "上次通知尚未核对")
            status = request["status"]
            require(request["enabled"] is self.enabled and type(status) is int and status in (200, 503),
                    "开关或响应状态不符")
            self.status = status
            self.started = min(clocks())
            return {"ok": True, "enabled": self.enabled, "status": status}
        if action == "end":
            expect = request["expect"]
            require(self.started is not None and type(expect) is int and expect >= 0, "未开始或通知次数无效")
            self.wait(expect)
            result = {"ok": True, "events": self.events, "window": [self.started, max(clocks())],
                      "quiet_ms": QUIET_MS}
            self.started = None
            self.events = []
            return result
        require(action == "finish" and self.started is None and not self.events, "通知步骤未完成或指令无效")
        self.wait(0)
        return {"ok": True}


def serve(listener, control):
    receiver = Receiver(listener)
    while True:
        # 同时到达时优先处理推送，避免把两步间的迟到记录划入下一步。
        ready, _, _ = select([listener, control], [], [])
        if listener in ready:
            receiver.receive()
            continue
        conn, _ = control.accept()
        with conn:
            conn.settimeout(2)
            try:
                with conn.makefile("rb") as stream:
                    request = json.loads(stream.readline(1024))
                reply = receiver.command(request)
            except Exception as exc:
                conn.sendall(compact({"ok": False, "error": reason(exc)}))
                return
            conn.sendall(compact(reply))
            if request["action"] == "finish":
                return


def listen():
    with socket.create_server(ADDRESS) as listener, socket.socket(socket.AF_UNIX) as control:
        control.bind(CONTROL)
        try:
            os.chmod(CONTROL, 0o600)
            control.listen()
            serve(listener, control)
        finally:
            os.unlink(CONTROL)


def run(request):
    deadline = time.monotonic() + TIMEOUT
    while True:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(TIMEOUT + 5)
            try:
                client.connect(CONTROL)
            except (FileNotFoundError, ConnectionRefusedError):
                require(request["action"] == "begin" and time.monotonic() < deadline, "通知接收器未就绪")
                time.sleep(.02)
                continue
            client.sendall(compact(request) + b"\n")
            with client.makefile("rb") as stream:
                reply = json.load(stream)
            if not reply["ok"]:
                raise ProbeError(reply["error"])
            return reply


if __name__ == "__main__":
    try:
        if sys.argv[1:] == ["listen"]:
            listen()
        else:
            print(json.dumps(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(reason(exc))
