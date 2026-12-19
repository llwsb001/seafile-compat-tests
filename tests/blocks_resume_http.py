"""分块 HTTP 原始回放。在一次 POST 内分段写入，另开连接读取进度及测试冲突。"""

import hashlib
import json
import re
import socket
import time

import multipart_http as form
from read_rpc_matrix import canonical, require, sha
import web_download_http as download
from zip_tasks_archive import digest
from zip_tasks_probe import clocks, window

REASONS = {**form.REASONS, 404: "Not Found", 443: "DERP"}
UNKNOWN = "No progress found.\n"
ERRORS = {
    # 此处锁定 C 的实测回执，即使请求缺块仍走配额错误分支。
    "commit-while-block-is-missing": (443, "Out of quota.\n"),
    "update-requires-commitonly": (400, "Only commit supported.\n"),
    "upload-progress-missing-id": (400, "Progress id not found"),
    "upload-progress-missing-callback": (400, "Callback not found"),
    "upload-progress-unknown-id": (400, UNKNOWN),
    "completed-upload-progress-is-cleared": (400, UNKNOWN),
    "interrupted-progress-cleared": (400, UNKNOWN),
    "index-progress-missing-id": (400, "task id not found"),
    "index-progress-unknown-id": (404, "Failed to get index progress"),
    "bad-range": (400, "Invalid Seafile-Content-Range"),
    "bad-offset-with-no-session": (400, "Upload offset is invalid.\n"),
    "bad-offset-after-restart": (400, "Upload offset is invalid.\n"),
    "ajax-update-rejects-range": (400, "No file uploaded.\n"),
}
FIRST = {"first-chunk-old-mtime", "first-chunk-new-mtime", "ajax-first", "update-first", "handoff-first"}


def file_info(step, item):
    if "-blks-api/" not in step["http"]["path"]:
        return form.file_info(item["text"])
    fields = {p["name"]: p["text"] for p in step["http"]["multipart"]}
    size = len(item["text"].encode())
    require(size == int(fields["file_size"]), "组合大小与表单不符")
    obj = {"block_ids": json.loads(fields["blockids"]), "size": size, "type": 1, "version": 1}
    return {"id": hashlib.sha1(json.dumps(obj).encode()).hexdigest(), "size": size}


def error_body(message):
    # C 对部分错误直接写入 LF，不做 JSON 转义。
    return ('{"error": "' + message + '"}').encode()


def check_reply(wire, status, body, rows=(), mime=form.JSON):
    actual, delim, payload = wire.partition(b"\r\n\r\n")
    require(delim, f"状态行、头部或次序不符，预期 {status}，实收 {len(wire)} 字节")
    first, *lines = actual.decode("ascii").split("\r\n")
    require(first.startswith(f"HTTP/1.1 {status} "), f"状态行、头部或次序不符，预期 {status}，实收 {len(wire)} 字节")
    headers = {}
    for line in lines:
        key, value = line.split(": ", 1)
        lower = key.lower()
        require(lower not in headers, f"状态行、头部或次序不符，预期 {status}，实收 {len(wire)} 字节")
        headers[lower] = value
    expected = {k.lower(): v for k, v in rows}
    expected.update({"content-length": str(len(body)), "connection": "close"})
    if mime is not None:
        expected["content-type"] = mime
    require(headers == expected, f"状态行、头部或次序不符，预期 {status}，实收 {len(wire)} 字节")
    require(payload == body, "HTTP 正文字节不符")
    canonical_line = f"HTTP/1.1 {status}"
    canonical_rows = sorted([k, v] for k, v in expected.items())
    canonical_head = "\r\n".join([canonical_line, *(k + ": " + v for k, v in canonical_rows)]).encode("ascii")
    return canonical_line, canonical_rows, canonical_head + delim + body


def response(step, route):
    name = step["name"]
    if name in ERRORS:
        code, msg = ERRORS[name]
        cors = form.cors(route) if name.startswith(("bad-offset-", "ajax-update-rejects-")) else []
        return code, cors, form.JSON, error_body(msg)
    if route == "upload-raw-blks-api":
        return 200, [], form.JSON, b'"OK"'
    if route in ("upload-blks-api", "update-blks-api"):
        item, = step["writes"]
        oid = file_info(step, item)["id"]
        body = json.dumps({"id": oid}) if route == "upload-blks-api" else oid
        return 200, [], form.JSON, body.encode()
    if name in FIRST:
        return 200, form.cors(route), "text/plain", b'{"success": true}'
    return form.response(step, route)


def parse(step, wire, record, values, head, files):
    spec = step["http"]
    if spec.get("interrupt_multipart"):
        return form.parse(step, wire, record["window"], head, files, record)
    route = spec["path"].split("/")[1]
    case = {"route": route, "method": spec["method"], "request": sha(canonical(spec))}
    if spec["method"] == "OPTIONS":
        if wire:
            check_reply(wire, 405, b"", mime=None)
        return {**case, "silent": True, "status": None, "status_line": None, "headers": [],
                "size": 0, "body_sha256": digest(b""), "raw": digest(b"")}
    if route == "files":
        item = files["handoff.txt"]
        raw, delim, body = wire.partition(b"\r\n\r\n")
        require(delim and form.file_info(item["text"])["id"] == item["id"] == values["handoff_file"]
                and body == item["text"].encode(), "接管后的下载内容或对象不符")
        code, line, rows, normalized, modified = download.parse_head(
            raw, record["window"], (item["id"], item["id"]), True)
        record["last_modified"] = modified
        download.check_disposition(spec["path"], spec, dict(rows), "download", code)
        require(code == 200 and len(rows) == 9 and dict(rows).items() >= {
            "access-control-allow-origin": "*", "content-length": str(len(body)), "connection": "close",
        }.items(), "下载状态或响应头不符")
        raw = normalized + delim + body
    elif route == "repo":
        alias = step.get("capture") or ("before_block" if step["name"].startswith("uncommitted") else "before_resume")
        require(alias == step.get("capture") or values[alias] == head, "部分上传改变了 HEAD")
        code = 200
        actual = json.dumps({"is_corrupted": 0, "head_commit_id": head}).encode()
        line, rows, normalized = check_reply(wire, code, actual, mime="text/plain")
        body = actual.replace(head.encode(), ("$" + alias).encode())
        raw = normalized.removesuffix(actual) + body
    else:
        code, rows, mime, body = response(step, route)
        line, rows, raw = check_reply(wire, code, body, rows, mime)
    case.update(status=code, status_line=line, headers=rows, size=len(wire.partition(b"\r\n\r\n")[2]),
                raw=digest(raw), body_sha256=digest(body))
    value = {"size": len(body), "sha256": digest(body)}
    if spec.get("response") == "json":
        value = json.loads(body)
        case["json"] = sha(canonical(value))
    if "history" in step:
        observed = {"status": code, "headers": {}, "body": value}
        if spec.get("probe_upload_progress"):
            observed["progress"] = "partial"
        case["historical_match"] = canonical(observed) == canonical(step["history"]["http"])
    return case


def progress_reply(wire, length):
    body = wire.partition(b"\r\n\r\n")[2]
    match = re.fullmatch(rb'v7Progress\(\{"uploaded": (0|[1-9]\d*), "length": ([1-9]\d*)\}\);', body)
    require(match and int(match[2]) == length, "进度回调、原文或总长度不符")
    _, _, normalized = check_reply(wire, 200, body)
    return int(match[1]), normalized


def query_active(progress_id, length, sent, traces, polls, previous=None):
    spec = {"method": "GET", "path": "/upload_progress",
            "query": {"X-Progress-ID": progress_id, "callback": "v7Progress"}}
    headers, _ = form.request_bytes(spec, {})
    deadline = time.monotonic() + 5
    require(0 < sent < length, "进度查询必须在正文接收途中")
    while True:
        _, wire = form.fetch(spec, headers, b"")
        trace = {"method": "GET", "request_raw": digest(headers)}
        if wire.startswith(b"HTTP/1.1 400 "):
            _, _, normalized = check_reply(wire, 400, error_body(UNKNOWN))
            require(previous is None, "已出现的上传进度提前消失")
            trace.update(status=400, raw=digest(normalized))
        else:
            uploaded, normalized = progress_reply(wire, length)
            require((previous or 0) <= uploaded <= sent, "进度倒退或超过已发送字节数")
            previous = uploaded
            trace.update(status=200, uploaded=uploaded, length=length, raw=digest(normalized))
            if uploaded == sent:
                traces.append(trace)
                return
        require(time.monotonic() < deadline, "未观察到完整的已发送前缀进度")
        polls.append(trace)
        time.sleep(.02)


def monitored(spec, headers, payload, normalized, polls):
    """冻结请求保持半程停顿。新增请求还在中断前验证重复 ID 不会覆盖原进度。"""
    aborted = spec.get("interrupt_multipart")
    length, key = len(payload), spec["query"]["X-Progress-ID"]
    split = length // 2
    traces = []
    with socket.create_connection(("127.0.0.1", 8082), timeout=12) as sock:
        sock.sendall(headers + payload[:split])
        query_active(key, length, split, traces, polls)
        if aborted:
            _, wire = form.fetch({}, headers, payload)
            _, _, dup_normalized = check_reply(wire, 400, error_body("Duplicate progress id.\n"))
            traces.append({"method": "POST", "request_raw": digest(normalized + payload),
                           "status": 400, "raw": digest(dup_normalized)})
            query_active(key, length, split, traces, polls, split)
            end = length * 3 // 4
            sock.sendall(payload[split:end])
            query_active(key, length, end, traces, polls, split)
            sock.shutdown(socket.SHUT_WR)
        else:
            end = length
            sock.sendall(payload[split:])
        with sock.makefile("rb") as stream:
            wire = stream.read(16385)
        require(len(wire) <= 16384, "进度请求响应过大")
    actual = [dict(t) for t in traces]
    if aborted:
        actual[1]["request_raw"] = digest(headers + payload)
    return payload[:end], wire, traces, actual


def exchange(step, values, head, files, polls):
    spec = step["http"]
    headers, payload = form.request_bytes(spec, values)
    normalized = form.normalized_headers(spec, headers, values)
    start, traces, actual = clocks(), [], []
    if spec.get("probe_upload_progress"):
        sent, wire, traces, actual = monitored(spec, headers, payload, normalized, polls)
    elif spec["method"] == "OPTIONS":
        with socket.create_connection(("127.0.0.1", 8082), timeout=12) as sock:
            before = time.monotonic_ns()
            sent, wire = b"", download.fetch(sock, headers, "silent")
            observation_ns = time.monotonic_ns() - before
            if not wire:
                require(observation_ns >= 1_000_000_000, "按块预检观察窗口不足一秒")
    else:
        sent, wire = form.fetch(spec, headers, payload)
        if "await_status" in step:
            require(spec["method"] == "GET" and step["await_status"] == 400, "仅允许轮询进度清理")
            deadline = time.monotonic() + 5
            while wire.startswith(b"HTTP/1.1 200 "):
                progress_id = spec["query"]["X-Progress-ID"]
                length, count = values[progress_id]
                uploaded, poll_normalized = progress_reply(wire, length)
                require(uploaded == count and time.monotonic() < deadline, "进度未清理或内容不符")
                polls.append({"method": "GET", "request_raw": digest(headers), "status": 200,
                              "raw": digest(poll_normalized)})
                time.sleep(.02)
                sent, wire = form.fetch(spec, headers, payload)
    end = clocks()
    record = {"request_sha256": digest(headers + sent), "wire_sha256": digest(wire), "window": window(start, end),
              "clocks": [start, end], "content_length": len(payload), "sent_bytes": len(sent)}
    if spec["method"] == "OPTIONS":
        record["observation_ns"] = observation_ns
    case = parse(step, wire, record, values, head, files)
    case.update(request_raw=digest(normalized + sent), content_length=len(payload), sent_bytes=len(sent),
                sent_sha256=digest(sent), streamed=bool(traces))
    if traces:
        case["progress"], record["progress"] = traces, actual
    return case, record
