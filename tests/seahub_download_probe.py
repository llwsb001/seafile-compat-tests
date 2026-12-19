"""只在服务容器内绑定本地端口。逐次核对授权回调、响应字节和下载事件。"""

from contextlib import contextmanager
from http.client import parse_headers
from http.server import HTTPServer
from io import BytesIO
import json
import os
from pathlib import Path
import re
import socket
from socketserver import StreamRequestHandler
import sys
from threading import Thread
from urllib.parse import quote, urlencode

import read_rpc_matrix as rpc
from read_rpc_matrix import canonical, require, sha
from v7_seahub import decode_segment, internal_token
import web_download_http as http
import web_download_probe as download
from zip_tasks_archive import digest, request_bytes
from zip_tasks_probe import clocks, substitute, wait_for, window

REASONS = {**http.REASONS, 404: "Not Found", 429: "DERP"}
RESPONSE_HEADERS = {
    "connection", "content-length", "content-type", "content-range", "etag", "cache-control", "accept-ranges",
    "content-disposition", "x-content-type-options", "access-control-allow-origin",
}


def callback_fields(query, headers):
    # 与原版 json_dumps(JSON_COMPACT) 的键序和字段省略规则逐字对照。
    fields = {}
    if "repo" in query:
        fields["op"] = query["op"]
    if query["token"] is not None:
        fields["token"] = query["token"]
    if "repo" in query:
        fields["path"] = query["file"]
    fields["ip_addr"] = headers.get("X-Forwarded-For", "127.0.0.1").split(",")[0]
    if "User-Agent" in headers:
        fields["user_agent"] = headers["User-Agent"]
    return json.dumps(fields, ensure_ascii=False, separators=(",", ":")).encode()


def verify_callback(step, site_root, symbols, secret, start, line, headers, body):
    rule = step["callback"]
    require(rule is not None, "该请求不应回调")
    query = substitute(rule["request"], symbols)
    kind = "repo" if "repo" in query else "share"
    path = (f"repos/{query['repo']}/check-access/" if kind == "repo" else "check-share-link-access/?type=file")
    target = site_root + "api/v2.1/internal/" + path
    require(line == f"POST {target} HTTP/1.1\r\n".encode(), "回调方法或目标错误")
    for key, expected in (("Host", "127.0.0.1:8000"), ("Content-Type", "application/json"),
                          ("User-Agent", "Seafile Server"), ("Cookie", query["cookie"])):
        require(headers.get_all(key) == (None if expected is None else [expected]), f"回调 {key} 不符")
    auth, = headers.get_all("Authorization", [])
    require(internal_token(auth, secret), "回调内部认证错误")
    claims = json.loads(decode_segment(auth.split()[1].split(".")[1]))
    lo, hi = window(start, clocks())
    require(set(claims) == {"is_internal", "exp"} and type(claims["exp"]) is int
            and lo <= claims["exp"] - 300 <= hi, "回调时效错误")
    require(body == callback_fields(query, step["http"].get("headers", {})), "回调 JSON 字节不符")
    response = b"" if rule["response"] is None else json.dumps(substitute(rule["response"], symbols)).encode()
    # 原文比对完成后，跨副本只用样本中的库别名，保留字段顺序、空格和转义。
    normalized = [site_root, rule["request"], digest(body)]
    case = {"kind": kind, "status": rule["status"], "request": sha(canonical(normalized)),
            "response": sha(json.dumps(rule["response"])) if response else digest(b"")}
    return case, response


class Callback(StreamRequestHandler):
    def handle(self):
        self.connection.settimeout(5)
        try:
            line = self.rfile.readline(2048)
            lines = []
            while True:
                field = self.rfile.readline(8192)
                require(field.endswith(b"\r\n") and len(lines) < 32, "回调头不完整")
                lines.append(field)
                if field == b"\r\n":
                    break
            raw = b"".join(lines)
            headers = parse_headers(BytesIO(raw))
            size, = headers.get_all("Content-Length", [])
            require(0 < int(size) <= 8192, "回调正文过长")
            body = self.rfile.read(int(size))
            case, response = verify_callback(*self.server.expected, line, headers, body)
            self.server.replies.append((case, digest(line + raw + body)))
            status = case["status"]
        except Exception as exc:
            self.server.failures.append(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
            status, response = 500, b"{}"
        self.wfile.write((f"HTTP/1.0 {status} {REASONS[status]}\r\nContent-Type: application/json\r\n"
                          f"Content-Length: {len(response)}\r\n\r\n").encode() + response)


@contextmanager
def mock_server():
    with HTTPServer(("127.0.0.1", 8000), Callback) as server:
        server.replies, server.failures = [], []
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join()


def parse_head(head, route, status, oid, symbols):
    line, *lines = head.decode("ascii").split("\r\n")
    require(line.startswith(f"HTTP/1.1 {status} "), "HTTP 状态行不符")
    rows = []
    for field in lines:
        key, value = field.split(": ", 1)
        lower = key.lower()
        require(lower in RESPONSE_HEADERS, "意外的响应头")
        if lower == "etag":
            require(oid and value == symbols[oid[1:]], "ETag 与样本文件不符")
            value = oid
        if status == 304 and lower == "content-length" and value == "0":
            continue
        rows.append([lower, value])
    headers = dict(rows)
    scope = "private" if route == "repos" else "public"
    require(len(headers) == len(rows) and headers.get("etag") == oid
            and headers.get("cache-control") == (f"{scope}, no-cache" if oid else None)
            and headers.get("connection") == "close", "响应头重复、缓存范围或连接不符")
    rows.sort()
    canonical_line = f"HTTP/1.1 {status}"
    normalized = "\r\n".join([canonical_line, *(k + ": " + v for k, v in rows)]).encode()
    return canonical_line, rows, normalized


def check_body(step, symbols, inputs, headers, body):
    headers = {k.lower(): v for k, v in headers.items()}
    spec, status, oid = step["http"], step["status"], step["object"]
    if status == 304:
        require(headers.get("content-length") in (None, "0") and not body, "304 响应长度不符")
    else:
        require(headers.get("content-length") == str(len(body)), "响应长度不符")
    if status not in (200, 206):
        expected = b"" if step["error"] is None else (step["error"] + "\n").encode()
        require(body == expected, f"错误或条件命中正文不符，收到 {len(body)} 字节")
        if status == 416:
            require(headers.get("content-range") == "bytes */18", "错误区间总长不符")
        return None
    if oid == "$file_id":
        data = inputs["content_a"]
    elif oid == "$object":
        data = http.SEALED
    else:
        data = http.content(symbols, inputs, oid, "")
    size = len(data)
    if step["span"]:
        lo, hi = step["span"]
        require(status == 206 and headers.get("accept-ranges") == "bytes"
                and headers.get("content-range") == f"bytes {lo}-{hi}/{size}", "下载区间不符")
        data = data[lo:hi + 1]
        if hi + 1 < size:
            size = 0
    else:
        require(status == 200 and "content-range" not in headers, "非预期的区间")
    require(body == data and headers.get("access-control-allow-origin") == ("*" if status == 200 else None),
            "文件正文或跨域响应头不符")
    rule = step["callback"]
    link = "repo" not in rule["request"]
    view = step.get("operation", spec.get("query", {}).get("op")) == "view"
    op = "view" if view else ("download-link" if link else "download")
    path = rule["response"]["file_path"] if link else rule["request"]["file"]
    http.check_disposition("/files/mock/" + quote(path.split("/")[-1], safe=""), spec, headers, op, status)
    if not size:
        return None
    store = "$encrypted" if oid == "$secret" else "$repo"
    kind = "link-file-download" if op == "download-link" else "web-file-download"
    user = symbols["owner"] if link else rule["response"]["user"]
    return store, {"msg_type": kind, "user_name": user, "repo_id": symbols[store[1:]], "bytes": size}


class Session(download.Session):
    def request(self, step):
        spec, server = step["http"], self.server
        path = spec["path"].format_map({key: quote(self.symbols[key], safe="")
                                        for key in re.findall(r"{(\w+)}", spec["path"])})
        route = path.split("/")[1]
        if "query" in spec:
            path += "?" + urlencode(spec["query"])
        resolved = substitute(spec, self.symbols)
        payload = resolved.get("body", "").encode()
        if payload:
            resolved["headers"]["Content-Length"] = str(len(payload))
        request = request_bytes(resolved, path) + payload
        start = clocks()
        server.expected = (step, self.payload["site_root"], self.symbols, self.secret, start)
        with socket.create_connection(("127.0.0.1", 8082), timeout=10) as sock:
            wire = http.fetch(sock, request, "close")
        end = clocks()
        require(not server.failures, "; ".join(server.failures))
        require(len(server.replies) == int(step["callback"] is not None), "回调次数不符")
        callback, original = server.replies.pop() if server.replies else (None, None)
        record = {"request_sha256": digest(request), "wire_sha256": digest(wire), "callback_sha256": original,
                  "http_window": window(start, end), "http_clocks": [start, end], "last_modified": None}
        head, body = wire.split(b"\r\n\r\n", 1)
        values = [self.secret, self.symbols.get("password")]
        if rule := step["callback"]:
            values.extend(rule["request"].get(key) for key in ("token", "cookie"))
        require(all(not value or value.encode() not in head for value in values), "响应头含未脱敏字段")
        line, rows, normalized = parse_head(head, route, step["status"], step["object"], self.symbols)
        result = check_body(step, self.symbols, self.inputs, dict(rows), body)
        case = {"method": spec["method"], "request": sha(canonical(spec)), "route": route, "connection": "close",
                "callback": callback, "status": step["status"], "status_line": line, "headers": rows, "size": len(body),
                "raw": digest(normalized + b"\r\n\r\n" + body), "body_sha256": digest(body)}
        event = None
        if result:
            store, event = result
            case.update(stats_bytes=event["bytes"], stats_store=store, stats_type=event["msg_type"])
        return case, record, event


def run(payload):
    from c_identity import listeners

    pid = payload["pid"]
    proc = Path("/proc") / str(pid)
    pipe = Path(os.environ["SEAFILE_DATA_DIR"]) / "seafile.sock"
    wait_for(lambda: listeners(proc, pipe, 8082), "Unix socket 与 HTTP 监听归属不符")
    root = os.environ["SITE_ROOT"]
    require(root in ("/", "/seafile/") and root == payload["site_root"]
            and (proc / "environ").read_bytes().split(b"\0").count(b"SITE_ROOT=" + root.encode()) == 1,
            "服务进程的 SITE_ROOT 与场景不符")
    client = rpc.client_for(pid)
    result = {"client_sha256": download.web.identity(pid, payload["config"], None), "port": 8082, "site_root": root,
              "repo_count": client.seafile_count_repos(), "cases": [], "polls": {}}
    rid, path, oid = payload["check"]
    require(client.peer == pid and client.seafile_get_file_id_by_path(rid, path) == oid, "进程或实际数据不符")
    before = client.calls
    session = Session(client, {**payload, "previous": None, "save": None}, result)
    session.secret = os.environ["JWT_PRIVATE_KEY"]
    with mock_server() as session.server:
        session.run()
    require(not session.server.replies and not session.server.failures, "多余的回调")
    count = sum("rpc" in step for step in payload["steps"])
    require(client.calls - before == count + sum(map(len, result["polls"].values())), "实际 RPC 调用数不符")
    return result


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
