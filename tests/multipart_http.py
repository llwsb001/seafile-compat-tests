"""在隔离网络中传输原始表单。先验证整条响应，再处理随调用变化的时间和提交。"""

import hashlib
import json
import re
import socket
from urllib.parse import quote, urlencode

from read_rpc_matrix import canonical, require, sha
from web_download_http import parse_head
from zip_tasks_archive import digest
from zip_tasks_probe import TEMP, clocks, substitute, wait_for, window

BOUNDARY = "sqlite-v7-fixture-form-boundary"
JSON = "application/json; charset=utf-8"
REASONS = {200: "OK", 400: "Bad Request", 403: "Forbidden", 441: "DERP"}
# 原版错误有的在 JSON 字符串内直接写 LF，有的没有 LF。不能用 JSON 重编码。
ERRORS = {
    "no-token": (400, "No token in url"),
    "wrong-op": (403, "Operation does not match access token."),
    "expired": (403, "Access token not found."),
    "boundary": (400, "Wrong boundary in url"),
    "parent": (400, "Invalid parent dir.\n"),
    "file": (400, "No file uploaded.\n"),
    "unknown-parent": (400, "Parent dir doesn't exist.\n"),
    "replace": (400, "Invalid argument replace.\n"),
    "target": (400, "No target file.\n"),
    "target-ajax": (400, "No target file."),
    "absent": (441, "File does not exist.\n"),
}
EARLY = {"no-token", "wrong-op", "expired", "boundary"}


def multipart_body(parts):
    """与 compare_fileserver.multipart_body 保持字节相同，容器内不加载宿主的回放依赖。"""
    delimiter = ("--" + BOUNDARY).encode()
    body = bytearray()
    for part in parts:
        name = part["name"]
        require(name.isascii() and name.replace("_", "").isalnum(), "表单字段名非法")
        disposition = f'Content-Disposition: form-data; name="{name}"'
        if "filename" in part:
            filename = part["filename"]
            require(not any(c in filename for c in '\r\n"\\'), "样本文件名含保留字符")
            disposition += f'; filename="{filename}"\r\nContent-Type: application/octet-stream'
        data = part["text"].encode()
        require(delimiter not in data, "样本正文含分隔符")
        body.extend(b"\r\n".join([delimiter, disposition.encode(), b"", data, b""]))
    return "multipart/form-data; boundary=" + BOUNDARY, bytes(body) + delimiter + b"--\r\n"


def file_info(text):
    data = text.encode()
    # 样本均小于单块上限，空文件用全零 ID。
    obj = {"block_ids": [hashlib.sha1(data).hexdigest()], "size": len(data), "type": 1, "version": 1}
    oid = hashlib.sha1(json.dumps(obj).encode()).hexdigest() if data else "0" * 40
    return {"id": oid, "size": len(data)}


def request_bytes(spec, values):
    path = spec["path"].format_map({k: quote(v, safe="") for k, v in values.items() if isinstance(v, str)})
    if spec.get("query"):
        path += "?" + urlencode(spec["query"], doseq=True)
    headers = substitute(spec.get("headers", {}), values)
    payload = b""
    if "multipart" in spec:
        mime, payload = multipart_body(spec["multipart"])
        headers.setdefault("Content-Type", mime)
        headers["Content-Length"] = str(len(payload))
    lines = [f"{spec['method']} {path} HTTP/1.1", "Host: 127.0.0.1:8082",
             *(f"{k}: {v}" for k, v in headers.items()), "Connection: close", "", ""]
    return "\r\n".join(lines).encode("ascii"), payload


def normalized_headers(spec, headers, values):
    # 只替换路径或仓库头中已经过签发、摘要或实际库归属校验的字面值。
    aliases = re.findall(r"{(\w+)}", spec["path"])
    aliases += [v[1:] for v in spec.get("headers", {}).values() if v.startswith("$")]
    for alias in aliases:
        literal = values[alias].encode("ascii")
        require(headers.count(literal) == 1, "实际 HTTP 请求的动态字段缺失或重复")
        headers = headers.replace(literal, ("$" + alias).encode("ascii"))
    return headers


def streamed_prefix(spec, sent):
    source = next(p["text"].encode() for p in spec["multipart"] if "filename" in p)
    prefix = sent.split(b"Content-Type: application/octet-stream\r\n\r\n", 1)[1]
    require(0 < len(prefix) < len(source) and source.startswith(prefix), "断点不在第一个文件正文中")

    def started():
        files = [p for p in TEMP.rglob("*") if p.is_file()]
        if not files:
            return False
        require(len(files) == 1 and files[0].stat().st_mode & 0o777 == 0o600, "流式临时文件数量或权限不符")
        current = files[0].read_bytes()
        require(prefix.startswith(current), "临时文件内容超出已发前缀")
        return bool(current)

    wait_for(started, "未发送余下正文前服务端没有写入临时文件")


def fetch(spec, headers, payload):
    aborted = spec.get("interrupt_multipart")
    if spec.get("stream"):
        first = payload[:65536]
    elif aborted:
        first = payload.rsplit(b"\r\n", 2)[0][:-1]
    else:
        first = payload
    sent = first if aborted else payload
    with socket.create_connection(("127.0.0.1", 8082), timeout=12) as sock:
        sock.sendall(headers + first)
        if spec.get("stream"):
            streamed_prefix(spec, first)
        if aborted:
            sock.shutdown(socket.SHUT_WR)
        elif len(first) < len(payload):
            sock.sendall(payload[len(first):])
        with sock.makefile("rb") as stream:
            wire = stream.read(16385)
        require(len(wire) <= 16384, "HTTP 响应超过样本上限")
    return sent, wire


def cors(route):
    names = "x-requested-with, content-type, "
    if route != "update-aj":
        names += "content-range, content-disposition, "
    return [["Access-Control-Allow-Headers", names + "accept, origin, authorization"],
            ["Access-Control-Allow-Methods", "GET, POST, PUT, PATCH, DELETE, OPTIONS"],
            ["Access-Control-Allow-Origin", "*"], ["Access-Control-Max-Age", "86400"]]


def response(step, route):
    spec, error = step["http"], step.get("error")
    rows = [] if error in EARLY else cors(route)
    code, mime = 200, JSON
    if error:
        code, message = ERRORS[error]
        body = ('{"error": "' + message + '"}').encode()
    elif spec["method"] == "OPTIONS":
        body = b""
    else:
        entries = [{"name": item["name"], **file_info(item["text"])} for item in reversed(step["writes"])]
        require(entries, "成功上传缺少预期文件")
        if route == "upload-aj" and "application/json" not in spec.get("headers", {}).get("Accept", ""):
            mime = "text/plain"
        if route.endswith("-aj") or route == "upload-api" and "ret-json" in spec.get("query", {}):
            body = json.dumps(entries, ensure_ascii=False).encode()
        else:
            body = b"\t".join(e["id"].encode() for e in entries)
    return code, rows, mime, body


def check_headers(raw, code, expected_rows, mime, body_len):
    first, *lines = raw.decode("ascii").split("\r\n")
    require(first.startswith(f"HTTP/1.1 {code} "), f"HTTP 状态行、头部或次序不符，预期 {code}")
    actual = {}
    for line in lines:
        key, value = line.split(": ", 1)
        lower = key.lower()
        require(lower not in actual, f"HTTP 状态行、头部或次序不符，预期 {code}")
        actual[lower] = value
    expected = {k.lower(): v for k, v in expected_rows}
    expected.update({"content-length": str(body_len), "content-type": mime, "connection": "close"})
    require(actual == expected, f"HTTP 状态行、头部或次序不符，预期 {code}")
    rows = sorted([k, v] for k, v in expected.items())
    line = f"HTTP/1.1 {code}"
    return line, rows, "\r\n".join([line, *(k + ": " + v for k, v in rows)]).encode("ascii")


def parse(step, wire, period, head, files, record):
    spec = step["http"]
    route = spec["path"].split("/")[1]
    case = {"route": route, "method": spec["method"], "request": sha(canonical(spec))}
    if spec.get("interrupt_multipart"):
        require(not wire and record["sent_bytes"] < record["content_length"], "中断后有响应或误发完整正文")
        case.update(status=None, status_line=None, headers=[], size=0, body_sha256=digest(wire), raw=digest(wire))
        observed = {"body": {"client": "interrupted"}}
    else:
        raw, delimiter, body = wire.partition(b"\r\n\r\n")
        require(delimiter, "HTTP 头部不完整")
        normalized = body
        if route == "files":
            file = files["memo.txt"]
            require(file_info(file["text"])["id"] == file["id"] and body == file["text"].encode(),
                    "下载内容或对象与表单输入不符")
            code, line, rows, raw, modified = parse_head(raw, period, (file["id"], file["id"]), True)
            record["last_modified"] = modified
            require(code == 200 and dict(rows) == {
                "etag": file["id"], "last-modified": "<http-date>", "cache-control": "max-age=3600",
                "access-control-allow-origin": "*", "content-type": "text/plain; charset=gbk",
                "content-length": str(len(body)), "x-content-type-options": "nosniff", "connection": "close",
                "content-disposition": 'attachment;filename*=utf-8\'\'memo.txt;filename="memo.txt"',
            }, "下载状态或响应头不符")
        else:
            if route == "repo":
                code, rows, mime = 200, [], "text/plain"
                expected = json.dumps({"is_corrupted": 0, "head_commit_id": head}).encode()
                alias = "$head" if step.get("capture") == "head" else "$initial_head"
                normalized = expected.replace(head.encode(), alias.encode())
            else:
                code, rows, mime, expected = response(step, route)
            line, rows, raw = check_headers(raw, code, rows, mime, len(body))
            require(body == expected, f"HTTP 正文原始字节不符，收到 {len(body)} 字节")
        value = (json.loads(normalized) if spec.get("response") == "json" else
                 {"size": len(body), "sha256": digest(body)})
        observed = {"status": code, "headers": {}, "body": value}
        case.update(status=code, status_line=line, headers=rows, size=len(body), body_sha256=digest(normalized),
                    raw=digest(raw + delimiter + normalized))
        if spec.get("response") == "json":
            case["json"] = sha(canonical(value))
    if "history" in step:
        case["historical_match"] = canonical(observed) == canonical(step["history"]["http"])
    return case


def exchange(step, values, head, files):
    spec = step["http"]
    headers, payload = request_bytes(spec, values)
    start = clocks()
    sent, wire = fetch(spec, headers, payload)
    end = clocks()
    period = window(start, end)
    record = {"request_sha256": digest(headers + sent), "wire_sha256": digest(wire), "window": period,
              "clocks": [start, end], "content_length": len(payload), "sent_bytes": len(sent)}
    case = parse(step, wire, period, head, files, record)
    case.update(request_raw=digest(normalized_headers(spec, headers, values) + sent),
                content_length=len(payload), sent_bytes=len(sent), sent_sha256=digest(sent),
                streamed=bool(spec.get("stream")))
    return case, record
