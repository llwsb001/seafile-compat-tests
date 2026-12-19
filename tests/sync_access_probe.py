"""在隔离容器内向同一进程发 Searpc 和 HTTP，核对原帧、原版客户端解码与连接尾部。"""

import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
from urllib.parse import urlencode

from ccnet_probe import call
import read_rpc_matrix as rpc
from read_rpc_matrix import canonical, require, sha
import web_access_probe as web
from zip_tasks_probe import clocks, digest_case, normalize_event, substitute, wait_for, window

REASONS = {200: "OK", 400: "Bad Request", 403: "Forbidden", 404: "Not Found", 443: "DERP", 444: "DERP", 445: "DERP"}
BAD = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n"
DOUBLE = BAD + b"\r\n" + BAD + b"Connection: close\r\n\r\n"
TOKEN = "Seafile-Repo-Token"


def digest(data):
    return hashlib.sha256(data).hexdigest()


def mask(data, key):
    return bytes(a ^ b for a, b in zip(data, bytes.fromhex(key), strict=True))


def canonical_wire(status, body):
    rows = [("connection", "close"), ("content-length", str(len(body)))]
    if body:
        rows.append(("content-type", "text/plain"))
    rows.sort()
    return ("\r\n".join([f"HTTP/1.1 {status}", *(f"{k}: {v}" for k, v in rows)]) + "\r\n\r\n").encode("ascii") + body


def parse(wire, double, allowed=REASONS):
    """缺同步头的四个入口原版 C 发送两次 400，标准 HTTP/1.1 实现发送单次 400。"""
    if double and wire == DOUBLE:
        return 400, b""
    head, delimiter, body = wire.partition(b"\r\n\r\n")
    require(delimiter, "状态行、长度、头顺序或连接尾部不符")
    first, *lines = head.decode("ascii").split("\r\n")
    status = int(first.split()[1])
    require(status in allowed and first.startswith(f"HTTP/1.1 {status} "), "状态行、长度、头顺序或连接尾部不符")
    headers = {}
    for line in lines:
        key, value = line.split(": ", 1)
        lower = key.lower()
        require(lower not in headers, "状态行、长度、头顺序或连接尾部不符")
        headers[lower] = value
    expected = {"content-length": str(len(body)), "connection": "close"}
    if body:
        expected["content-type"] = "text/plain"
    require(headers == expected, "状态行、长度、头顺序或连接尾部不符")
    if double:
        require(status == 400 and not body, "缺头响应的 400 语义不符")
    return status, body


def fetch(request):
    with socket.create_connection(("127.0.0.1", 8082), timeout=8) as sock:
        sock.sendall(request)
        with sock.makefile("rb") as stream:
            wire = stream.read(16385)
        require(0 < len(wire) <= 16384, "同步响应为空或超过样本上限")
        return wire


def exchange(step, symbols, heads, views, owners):
    spec = step["http"]
    path = spec["path"].format_map(symbols)
    parts = path.split("/")
    rid = None if path == "/protocol-version" else parts[2]
    route = ("protocol-version" if not rid else "head" if parts[-1] == "HEAD" else parts[3])
    query = substitute(spec.get("query", {}), symbols)
    target = path + ("?" + urlencode(query) if query else "")
    headers = substitute(spec.get("headers", {}), symbols)
    if "Authorization" in headers:
        headers["Authorization"] = "Token " + headers["Authorization"]
    lines = [f"{spec['method']} {target} HTTP/1.1", "Host: 127.0.0.1:8082",
             *(f"{k}: {v}" for k, v in headers.items()), "Connection: close", "", ""]
    request = "\r\n".join(lines).encode("ascii")
    start = clocks()
    wire = fetch(request)
    end = clocks()
    span = window(start, end)
    double = step["name"] in {"missing-sync-token", "missing-head-token", "missing-commit-token", "missing-quota-token"}
    code, body = parse(wire, double)
    normalized = canonical_wire(code, body)
    case = {"method": spec["method"], "route": route, "request": sha(canonical(spec)), "raw": digest(normalized),
            "body_sha256": digest(body), "status": code, "size": len(body), "responses": 1}
    record = {"request_sha256": digest(request), "wire_sha256": digest(wire),
              "normalized_sha256": digest(normalized), "window": span, "clocks": [start, end]}
    event = None
    if route == "head" and code == 200:
        expected = {"is_corrupted": 0, "head_commit_id": heads[rid]}
        require(body == json.dumps(expected).encode(), "HEAD 与实际 master 不符")
        case["head"] = heads[rid]
    elif route == "commit" and code == 200:
        oid = parts[-1]
        actual = Path(os.environ["SEAFILE_DATA_DIR"]) / "storage/commits" / rid / oid[:2] / oid[2:]
        require(body == actual.read_bytes() and json.loads(body)["repo_id"] == rid
                and json.loads(body)["commit_id"] == oid, "提交正文、对象标识或库归属不符")
        case["commit"] = oid
    elif route == "protocol-version":
        require(body == b'{"version": 2}', "协议版本不符")
    elif route == "quota-check" and code == 400 and not double:
        require(body == b"Invalid delta parameter.\n", "配额错误正文不符")
    else:
        require(not body, "同步响应有额外正文")
    if route == "permission-check" and code == 200 and query.get("op") == "download":
        repo, file_path = views.get(rid, (rid, "/"))
        alias = (spec["headers"].get(TOKEN) or spec["headers"]["Authorization"])[1:]
        event = {"msg_type": "repo-download-sync", "user_name": owners[alias], "ip": "127.0.0.1",
                 "user_agent": query.get("client_name", ""), "repo_id": repo, "file_path": file_path}
    if "history" in step:
        selected = {k.lower(): [str(len(body))] for k in spec.get("response_headers", [])}
        value = json.loads(body) if spec.get("response") == "json" else {"size": len(body), "sha256": digest(body)}
        if isinstance(value, dict) and value.get("head_commit_id") == symbols.get("head") and "head" in symbols:
            value["head_commit_id"] = "$head"
        case["historical_match"] = step["history"]["http"] == {"status": code, "headers": selected, "body": value}
    return case, record, event


def observe(client, step, symbols, output, masks, pending):
    request = step["rpc"]
    text, raw, decoded = call(client, substitute(request, symbols))
    require(set(raw) == {"ret"}, "同步 RPC 出错")
    value = raw["ret"]
    if alias := step.get("capture"):
        require(request[0] == "seafile_generate_repo_token" and re.fullmatch("[0-9a-f]{40}", value)
                and alias not in symbols and value not in symbols.values() and text.count(json.dumps(value)) == 1,
                "签发值格式、原帧或唯一性不符")
        symbols[alias] = value
        output["issued"][alias] = sha(value)
        output["relay"][alias] = mask(value.encode(), masks[alias]).hex()
        text = text.replace(json.dumps(value), json.dumps("$" + alias))
        raw = decoded = {"ret": "$" + alias}
        value = "issued"
    elif pending is not None:
        event, record = pending
        require(request == ["pop_event", "seaf_server.event"] and isinstance(value, dict), "同步事件丢失或顺序不符")
        record["event_ctime"] = value["ctime"]
        record["event_end"] = clocks()
        record["event_window"] = window(record["clocks"][0], record["event_end"])
        text, raw, decoded = normalize_event((text, raw, decoded), event, record["event_window"], event["repo_id"])
        value = event["msg_type"]
    else:
        require(value is None if request[0] == "pop_event" else type(value) is int and value == 0,
                "意外的事件或管理结果")
    case = {**digest_case(request, text, raw, decoded), "result": value}
    if alias:
        case["alias"] = alias
    if "history" in step:
        case["historical_match"] = step["history"]["rpc"] == raw
    return case


def wait_past_registration(latest):
    # 两个时间源都必须超过首次请求的最后一秒，不能只等固定毫秒数。
    def advanced():
        sec, ns = clocks()
        return min(sec, ns // 1_000_000_000) > latest

    wait_for(advanced, "设备登记后时钟没有前进")


def run(payload):
    from c_identity import listeners

    pid = payload["pid"]
    proc = Path("/proc") / str(pid)
    data = Path(os.environ["SEAFILE_DATA_DIR"])
    wait_for(lambda: listeners(proc, data / "seafile.sock", 8082), "监听归属不符")
    client = rpc.client_for(pid)
    result = {"client_sha256": web.identity(pid, payload["config"], None), "repo_count": client.seafile_count_repos(),
              "cases": [], "issued": {}, "http": {}, "relay": {}}
    require(client.peer == pid, "实际 RPC 进程不符")
    symbols = payload["symbols"]
    for alias, previous in payload["previous"].items():
        token = mask(bytes.fromhex(previous["encoded"]), previous["mask"]).decode()
        require(sha(token) == previous["sha256"], "未使用本副本上一步签发值")
        symbols[alias] = token
    pending = None
    before = client.calls
    for step in payload["steps"]:
        name = step["name"]
        try:
            if "http" in step:
                require(pending is None, "未先核对上一次事件")
                if name == "update-device":
                    wait_past_registration(payload["registered_until"])
                case, record, event = exchange(step, symbols, payload["heads"], payload["views"], payload["owners"])
                result["http"][name] = record
                if event:
                    pending = (event, record)
            else:
                case = observe(client, step, symbols, result, payload["masks"], pending)
                pending = None
            result["cases"].append({**case, "name": name, "frozen": "history" in step})
        except Exception as exc:
            reason = str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__
            raise rpc.MatrixError(f"{name} {reason}") from None
    require(pending is None and client.calls - before == len(result["cases"]) - len(result["http"]),
            "未取事件或实际 RPC 数量不符")
    if queries := payload["queries"]:
        with sqlite3.connect((data / "seafile.db").as_uri() + "?mode=ro", uri=True) as conn:
            conn.create_function("fingerprint", 1, lambda token: None if token is None else sha(token))
            result["rows"] = {name: conn.execute(sql).fetchall() for name, sql in queries.items()}
    return result


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
