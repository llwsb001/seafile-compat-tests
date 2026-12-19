"""通过原始 TCP 核对状态行、头的顺序与重复项、实际正文、区间和统计字节数。"""

from email.utils import formatdate, parsedate_to_datetime
import hashlib
import os
from pathlib import Path
import re
import socket
import struct
import time
from urllib.parse import quote, unquote

from read_rpc_matrix import MatrixError, canonical, require, sha
from zip_tasks_archive import digest, request_bytes
from zip_tasks_probe import clocks, substitute, window

SEALED = "SQLite encrypted fixture v2\n密文恢复校验\n".encode()
LARGE = 9_437_189
CHUNK = 8 * 1024 * 1024
RANGES = {
    "link-token-range": (0, 3), "closed-range": (0, 3), "open-ended-range": (13, 24),
    "suffix-range": (20, 24), "end-clamped-to-file": (8, 24),
    "range-across-large-file-chunks": (CHUNK - 5, CHUNK + 5),
    "large-file-ends-at-exact-byte": (LARGE - 1, LARGE - 1), "link-last-byte": (24, 24),
    "head-range": (0, 3), "mixed-case-range": (2, 4), "first-range-wins": (0, 1),
    "range-over-buffer": (LARGE - 65537, LARGE - 1), "svg-range": (0, 3), "after-abort": (0, 3),
    "kelvin-range": (0, 3),
}
INVALID = {"unsatisfiable-position", "multiple-ranges-rejected", "reversed-range", "oversized-suffix",
           "range-trailing-space"}
CACHED = {"conditional-web-download", "cache-before-range", "block-cache", "block-wrong-op-cache",
          "missing-file-cache", "cache-consumes"}
LOCKED = {"locked-encrypted-download", "locked-owner-cannot-read", "owner-key-does-not-unlock-other-account",
          "next-request-sees-cleared-password", "restart-clears-encryption-key"}
REJECTED = {"old-after-restart", "old-at-handoff", "restart-clears-web-token", "expired-token-denied",
            "block-after-expiry", "cache-retry", "block-again", "concurrent-denied"}
ERRORS = {
    **{k: (403, b"Access token not found\n") for k in REJECTED},
    **{k: (400, b"Repo is encrypted. Please provide password to view it.\n") for k in LOCKED},
    **{k: (400, b"Invalid file id\n\n") for k in ("missing-file", "missing-block-file")},
    **{k: (400, b"Invalid URL\n") for k in ("bad-file-path", "bad-block-path")},
    **{k: (400, b"") for k in ("block-outside-file", "existing-block-outside-file")},
    **{k: (403, b"Operation does not match access token.\n") for k in ("upload-token-cannot-download", "file-wrong-op")},
    **{k: (304, b"") for k in CACHED},
    **{k: (416, b"") for k in INVALID},
    "folder-not-file": (500, b"(null)\n"),
}
REASONS = {200: "OK", 206: "Partial Content", 304: "Not Modified", 400: "Bad Request", 403: "Forbidden",
           416: "Requested Range Not Satisfiable", 500: "Internal Server Error"}


def fetch(sock, request, mode):
    if mode == "abort":
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
    sock.sendall(request)
    if mode == "silent":
        sock.settimeout(1)
        start = time.monotonic_ns()
        data = bytearray()
        try:
            while part := sock.recv(4096):
                data.extend(part)
                require(len(data) <= 65536, "静默窗口收到超长响应")
        except TimeoutError:
            require(not data and time.monotonic_ns() - start >= 1_000_000_000, "静默窗口不足一秒")
            return b""
        require(bool(data), "错用途块请求直接关闭连接")
        return bytes(data)
    data = bytearray()
    limit = None
    chunk = 512 if mode == "abort" else 65536
    while part := sock.recv(chunk if limit is None else limit - len(data)):
        data.extend(part)
        require(len(data) <= LARGE + 8192, "响应超过样本上限")
        if mode not in ("open", "abort"):
            continue
        if limit is None:
            head, sep, _ = data.partition(b"\r\n\r\n")
            if not sep:
                continue
            size, = re.findall(rb"\r\nContent-Length: (\d+)(?:\r\n|$)", head, re.IGNORECASE)
            limit = len(head) + 4 + (512 if mode == "abort" else int(size))
        if len(data) >= limit:
            require(len(data) == limit, "复用前响应有尾随数据")
            return bytes(data)
    require(mode not in ("open", "abort"), "未读到指定数据即断开")
    return bytes(data)


def parse_head(raw, stamp_range, expected_etag, cached):
    first, *lines = raw.decode("ascii").split("\r\n")
    code = int(first.split()[1])
    require(code in REASONS and first.startswith(f"HTTP/1.1 {code} "), "状态行不符")
    headers, modified = {}, None
    for line in lines:
        key, value = line.split(": ", 1)
        lower = key.lower()
        require(lower not in headers, "重复头或缺失文件 ETag")
        if lower == "last-modified":
            modified = int(parsedate_to_datetime(value).timestamp())
            require(formatdate(modified, usegmt=True) == value and stamp_range[0] <= modified <= stamp_range[1],
                    "Last-Modified 不在调用窗口")
            value = "<http-date>"
        if lower == "etag":
            require(expected_etag and expected_etag[1] == value, "ETag 与签发对象不符")
            value = expected_etag[0]
        headers[lower] = value
    require(headers.get("etag") == (expected_etag[0] if expected_etag else None),
            "重复头或缺失文件 ETag")
    require((modified is not None) == cached
            and headers.get("cache-control") == ("max-age=3600" if cached else None), "缓存头不符")
    if code == 304 and "content-length" in headers:
        require(headers.pop("content-length") == "0", "304 响应体长度非零")
    rows = sorted([k, v] for k, v in headers.items())
    canonical_line = f"HTTP/1.1 {code}"
    normalized = "\r\n".join([canonical_line, *(k + ": " + v for k, v in rows)]).encode("ascii")
    return code, canonical_line, rows, normalized, modified


def content(symbols, inputs, oid, path):
    if path.startswith("/blks/"):
        bid = path.split("/")[3]
        if bid == symbols.get("ciphertext"):
            block = Path(os.environ["SEAFILE_DATA_DIR"]) / "storage/blocks" / symbols["repo"] / bid[:2] / bid[2:]
            data = block.read_bytes()
            require(data != SEALED, "密文块变成明文")
        elif bid == symbols.get("second"):
            data = inputs["large_source"][CHUNK:]
        else:
            data = inputs["small_source"]
        require(hashlib.sha1(data).hexdigest() == bid, "请求块身份与样本内容不符")
        return data
    return {"$small": inputs["small_source"], "$large": inputs["large_source"], "$secret": inputs["small_source"],
            "$empty": b"", "$object": SEALED}[oid]


def check_disposition(path, spec, headers, op, status):
    headers = {k.lower(): v for k, v in headers.items()}
    leaf = path.partition("?")[0].split("/")[3]
    if path.startswith("/blks/"):
        firefox = any(k.lower() == "user-agent" and "firefox" in v.lower() for k, v in spec.get("headers", {}).items())
        value = f"attachment;filename*=\"utf-8' '{leaf}\"" if firefox else f'attachment;filename="{leaf}"'
        require(headers.get("content-disposition") == value and "content-type" not in headers
                and "x-content-type-options" not in headers, "块下载名称或类型不符")
        return
    name = unquote(leaf)
    ext = name[name.rfind("."):] if "." in name else ""
    fallback = name if name.isascii() else "download" + (ext if ext.isascii() else "")
    fallback = fallback.replace('"', "_").replace("\\", "_")
    kind = "attachment" if op == "download" or op == "download-link" and status == 200 else "inline"
    expected = f"{kind};filename*=utf-8''{quote(name, safe='')};filename=\"{fallback}\""
    mime = {".txt": "text/plain; charset=gbk", ".svg": "image/svg+xml",
            ".mkv": "video/x-matroska"}.get(ext.lower(), "application/octet-stream")
    require(headers.get("content-disposition") == expected and headers.get("content-type") == mime
            and headers.get("x-content-type-options") == "nosniff"
            and headers.get("content-security-policy") == ("sandbox" if ext.lower() == ".svg" else None),
            "文件名、类型、预览或沙箱响应不符")


def check_body(name, code, headers, body, path, spec, op, payload):
    """返回应上报的字节数。区间只在原版最后一次读取满足条件时上报整个文件的大小。"""
    headers = {k.lower(): v for k, v in headers.items()}
    if name == "range-trailing-space":
        if code == 416:
            require(body == b"" and headers.get("content-range") == "bytes */25"
                    and headers.get("content-length") == "0", "拒绝尾空白区间头或正文不符")
            return 0
        require(code == 206 and headers.get("accept-ranges") == "bytes"
                and headers.get("content-range") == f"bytes 0-1/{len(payload)}"
                and headers.get("content-length") == "2" and body == payload[:2]
                and headers.get("access-control-allow-origin") is None, "规范化尾空白区间头或正文不符")
        check_disposition(path, spec, headers, op, code)
        return 0
    if name in ERRORS:
        require((code, body) == ERRORS[name], f"错误或缓存响应不符，状态 {code}，正文 {len(body)} 字节")
        if name in INVALID:
            require(headers.get("content-range") == "bytes */25", "拒绝区间缺失总长")
        if code != 304:
            require(headers.get("content-length") == str(len(body)), "错误正文长度不符")
        return 0
    size = len(payload)
    expected = payload
    report = size
    if name in RANGES:
        start, end = RANGES[name]
        expected = payload[start:end + 1]
        require(code == 206 and headers.get("accept-ranges") == "bytes"
                and headers.get("content-range") == f"bytes {start}-{end}/{size}", "实际返回区间不符")
        if end + 1 != size or name == "range-over-buffer":
            report = 0
    else:
        require(code == 200 and "content-range" not in headers, "非预期区间或状态")
    require(headers.get("content-length") == str(len(expected)), "声明长度不符")
    if name == "head-has-download-headers":
        expected, report = b"", 0
    if name == "abort-large":
        expected, report = expected[:512], 0
    if name in ("head-range", "block-head") and body == b"":
        report = 0
    else:
        require(body == expected, f"正文不符，收到 {len(body)} 字节")
    if name != "range-on-empty-file":
        check_disposition(path, spec, headers, op, code)
        require(headers.get("access-control-allow-origin") == ("*" if code == 200 else None), "跨域响应头不符")
    else:
        require("content-disposition" not in headers and "content-type" not in headers, "空文件区间误加下载头")
    return report


def exchange(session, step, sock, barrier=None):
    spec, name = step["http"], step["name"]
    mode = step.get("connection", "close")
    route, alias = spec["path"].split("/")[1:3]
    alias = alias.strip("{}")
    values = {**session.symbols, **session.tokens}
    path = spec["path"].format_map({k: quote(str(values[k]), safe="") for k in re.findall(r"{(\w+)}", spec["path"])})
    request = request_bytes(substitute(spec, values), path)
    if mode == "open":
        request = request.replace(b"Connection: close", b"Connection: keep-alive")
    if barrier:
        barrier.wait(timeout=10)
    start = clocks()
    wire = fetch(sock, request, mode)
    end = clocks()
    period = window(start, end)
    record = {"request_sha256": digest(request), "wire_sha256": digest(wire),
              "http_window": period, "http_clocks": [start, end], "last_modified": None}
    case = {"method": spec["method"], "request": sha(canonical(spec)), "route": route,
            "connection": mode, "alias": alias}
    if mode == "silent":
        if wire:
            head, body = wire.split(b"\r\n\r\n", 1)
            code, _, rows, _, _ = parse_head(head, period, None, True)
            require(code == 403 and body == b"Operation does not match access token.\n"
                    and dict(rows).get("content-length") == str(len(body)), "错用途块请求非 403 拒绝响应")
        case.update(status=None, headers=[], size=0, raw=digest(b""), body_sha256=digest(b""))
        return case, record, None
    head, body = wire.split(b"\r\n\r\n", 1)
    sensitive = [*session.tokens.values(), session.symbols.get("password")]
    require(all(not value or value.encode() not in head for value in sensitive), "响应头含未脱敏字段")
    if barrier and head.startswith(b"HTTP/1.1 403 "):
        name = "concurrent-denied"
    # 路由先校验 URL 与用途，/files/ 在检查缓存前加入文件的 ETag。
    found = name not in REJECTED | {"bad-file-path", "bad-block-path", "file-wrong-op", "upload-token-cannot-download"}
    signed = session.signed.get(alias)
    etag = (signed[2], values[signed[2][1:]]) if route == "files" and found else None
    code, line, rows, normalized, modified = parse_head(head, period, etag, found and name not in CACHED)
    record["last_modified"] = modified
    data = None if name in ERRORS and name != "range-trailing-space" else content(session.symbols, session.inputs, signed[2], path)
    report = check_body(name, code, dict(rows), body, path, spec, signed[3] if signed else None, data)
    canonical_body = b"" if name in ("head-range", "block-head") else body
    if name == "range-trailing-space":
        case.update(status=None, status_line=None, headers=[], size=0,
                    raw=digest(b""), body_sha256=digest(b""))
    else:
        case.update(status=code, status_line=line, headers=rows, size=len(canonical_body),
                    raw=digest(normalized + b"\r\n\r\n" + canonical_body), body_sha256=digest(canonical_body))
    event = None
    if report:
        store = "$repo" if signed[1] == "$virtual" else signed[1]
        kind = "link-file-download" if signed[3] == "download-link" else "web-file-download"
        event = {"msg_type": kind, "user_name": values[signed[4][1:]], "repo_id": values[store[1:]], "bytes": report}
        if name != "block-head":
            case.update(stats_bytes=report, stats_store=store, stats_type=kind)
    return case, record, event
