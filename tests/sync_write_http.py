"""原始同步写入 HTTP。核对字节、分支及发布窗口后才标记动态合并提交。"""

from base64 import b64decode
import hashlib
import json

from read_rpc_matrix import canonical, require, sha
import sync_access_probe as access
from sync_access_probe import digest
import sync_read_http as read
from sync_write_objects import expected_merge, merged_root
from zip_tasks_probe import clocks, substitute, window


def request(spec, path):
    if spec["method"] == "GET" or "json" in spec:
        return read.request(spec, path)
    data = b64decode(spec.get("body_base64", ""), validate=True)
    headers = {**spec.get("headers", {}), "Content-Length": str(len(data))}
    return read.request(dict(spec, headers=headers), path) + data


def parse(wire, double):
    if double or not wire.startswith(b"HTTP/1.1 446 "):
        return read.parse(wire, double)
    head, delimiter, body = wire.partition(b"\r\n\r\n")
    mime = b"Content-Type: text/plain\r\n" if body else b""
    require(delimiter and head == (b"HTTP/1.1 446 DERP\r\nContent-Length: " + str(len(body)).encode()
                                   + b"\r\n" + mime + b"Connection: close"), "缺块状态行、长度或头顺序不符")
    return 446, body


def verify_merge(symbols, oid, period):
    repo = symbols["repo"]
    data = read.stored("commits", repo, oid).read_bytes()
    stamp = json.loads(data)["ctime"]
    require(period and type(stamp) is int and period[0] <= stamp <= period[1], "合并时间不在发布窗口内")
    obj = expected_merge(symbols, stamp)
    # 两个父引用都不参与 commit_id 的哈希。必须比较整个提交原文。
    require(obj["commit_id"] == oid and data == json.dumps(obj, ensure_ascii=False).encode(),
            "合并提交 ID、父引用、元数据或原文不符")
    require(read.fs(repo, obj["root_id"]) == merged_root(symbols), "合并目录内容、顺序或冲突副本不符")
    return obj


def get_response(route, oid, symbols, head, merge_window, body):
    repo, merge = symbols["repo"], symbols.get("merge")
    if route == "block":
        require(oid in (symbols["left_block_id"], symbols["right_block_id"])
                and hashlib.sha1(body).hexdigest() == oid and read.stored("blocks", repo, oid).read_bytes() == body,
                "读取的块 ID、存储字节或归属不符")
        return body, {"size": len(body), "sha256": digest(body)}
    if route == "permission-check":
        require(not body, "上传权限响应含正文")
        return body, None
    if route == "head":
        value = {"is_corrupted": 0, "head_commit_id": head}
        require(body == json.dumps(value).encode(), "HEAD 字节与 master 不符")
        if head != merge:
            return body, value
        value["head_commit_id"] = "$merge"
    else:
        require(route == "commit" and body == read.stored("commits", repo, oid).read_bytes(), "提交响应与存储不符")
        if oid != merge:
            require(oid == symbols["left_commit_id"], "重启读回的提交不符")
            return body, read.commit(repo, oid)
        value = verify_merge(symbols, oid, merge_window)
        stamp = str(value["ctime"]).encode()
        body = body.replace(b'"ctime": ' + stamp, b'"ctime": 1' + b"0" * (len(stamp) - 1), 1)
        value.update(commit_id="$merge", ctime="<unix-seconds>")
    # 头部 Content-Length 和其它正文原字节都保留，动态值用相同宽度的占位符。
    require(body.count(merge.encode()) == 1, "合并提交动态字段数量不符")
    return body.replace(merge.encode(), b"$merge".ljust(40, b"_")), value


def exchange(step, symbols, head, merge_window):
    name = step["name"]
    spec = substitute(step["http"], symbols)
    path = spec["path"].format_map(symbols)
    _, prefix, repo, route, oid = path.split("/")
    require(prefix == "repo" and repo == symbols["repo"], "请求库不符")
    if oid == "HEAD":
        route = "head"
    raw = request(spec, path)
    start = clocks()
    wire = access.fetch(raw)
    end = clocks()
    double = access.TOKEN not in spec["headers"]
    status, body = parse(wire, double)
    require(status == step["status"], f"预期 {step['status']}，实际 {status}")
    case = {"method": spec["method"], "route": route, "request": sha(canonical(step["http"])),
            "status": status, "responses": 2 if double else 1, "size": len(body)}
    record = {"request_sha256": digest(raw), "wire_sha256": digest(wire), "clocks": [start, end],
              "window": window(start, end), "body_sha256": digest(body)}
    value = None
    if spec["method"] == "GET":
        body, value = get_response(route, oid, symbols, head, merge_window, body)
        if route == "commit":
            case["commit"] = value["commit_id"]
        if route == "block":
            case["block"] = oid
        if "capture" in step:
            require(step["capture"] == "merge" and step["capture_key"] == "head_commit_id"
                    and value["head_commit_id"] == "$merge", "合并提交捕获不符")
        wire = wire.partition(b"\r\n\r\n")[0] + b"\r\n\r\n" + body
    elif route in ("check-fs", "check-blocks"):
        value = read.expected_items(route, repo, repo, spec, oid, symbols)
        require(body == read.compact(value), "对象缺失列表与磁盘不符")
        case["missing"] = value
    elif name == "missing-block-list":
        value = [symbols["left_filename"]]
        require(body == read.compact(value), "缺块文件名或序列化不符")
        case["missing"] = value
    else:
        require(not body, f"意外响应正文 {len(body)} 字节")
    if spec["method"] == "PUT" and route == "block":
        case["block"] = oid
    case["raw"] = record["normalized_sha256"] = digest(wire)
    case["body_sha256"] = digest(body)
    read.history(step, case, value)
    return case, record
