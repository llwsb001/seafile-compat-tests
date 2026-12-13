"""同步读取的原始 HTTP 核对。提交按库取，FS 和块按源库取，旧预期仅作历史投影。"""

from base64 import urlsafe_b64decode, urlsafe_b64encode
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
from urllib.parse import urlencode
import zlib

from read_rpc_matrix import canonical, require, sha
import sync_access_probe as access
from sync_access_probe import digest
from zip_tasks_probe import clocks, substitute, window

EMPTY = "0" * 40
OID = re.compile("[0-9a-f]{40}")
LIFETIME = 72 * 3600
# 这些失败都没有正文。打包中途失败和错误参数的正文另外逐字节核对。
ERRORS = {
    400: {"head-multi-invalid", "empty-head-multi", "accessible-invalid-repo"},
    403: {"accessible-repo-token-mismatch", "readonly-upload-denied", "wrong-library-pack", "notification-mismatch"},
    404: {"missing-commit", "missing-file-map"},
    500: {"absent-head-tree", "missing-client-tree", "absent-block"},
}
# v2 granted 中 reader 的个人共享优先于群组，多个群组取可写权限。
GRANTS = {"personal": ("srepo", "r"), "docs": ("srepo", "r"), "priority": ("srepo", "r"),
          "near": ("grepo", "rw"), "groups": ("grepo", "rw"), "ancestor": ("grepo", "r"),
          "public": ("grepo", "r")}
# 自有列表排除了虚拟库，库主所在群组的授权另外带回 docs 和 near。
OWNER_GRANTS = {**dict.fromkeys(("origin", "priority", "groups", "ancestor", "public", "private", "personal"),
                                ("repo", "rw")), "docs": ("grepo", "r"), "near": ("grepo", "rw")}


def compact(value):
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode()


def request(spec, path):
    query = spec.get("query", {})
    target = path + ("?" + urlencode(query) if query else "")
    headers = dict(spec.get("headers", {}))
    data = b""
    if "json" in spec:
        data = json.dumps(spec["json"], ensure_ascii=False).encode()
        headers.update({"Content-Type": "application/json", "Content-Length": str(len(data))})
    lines = [f"{spec['method']} {target} HTTP/1.1", "Host: 127.0.0.1:8082",
             *(f"{k}: {v}" for k, v in headers.items()), "Connection: close", "", ""]
    return "\r\n".join(lines).encode("ascii") + data


def parse(wire, double):
    if double or not wire.startswith(b"HTTP/1.1 500 "):
        return access.parse(wire, double)
    head, sep, body = wire.partition(b"\r\n\r\n")
    content_type = b"Content-Type: text/plain\r\n" if body else b""
    require(sep and head == (b"HTTP/1.1 500 Internal Server Error\r\nContent-Length: "
                             + str(len(body)).encode() + b"\r\n" + content_type + b"Connection: close"),
            "500 状态行、长度、头顺序或连接尾部不符")
    return 500, body


def stored(kind, repo, oid):
    require(OID.fullmatch(oid), "存储对象标识无效")
    return Path(os.environ["SEAFILE_DATA_DIR"]) / "storage" / kind / repo / oid[:2] / oid[2:]


def commit(repo, oid):
    obj = json.loads(stored("commits", repo, oid).read_bytes())
    require(obj["repo_id"] == repo and obj["commit_id"] == oid, "提交或库归属不符")
    return obj


def fs(repo, oid):
    if oid == EMPTY:
        return {"dirents": [], "block_ids": []}
    data = zlib.decompress(stored("fs", repo, oid).read_bytes())
    require(hashlib.sha1(data).hexdigest() == oid, "FS 解压后对象标识不符")
    return json.loads(data)


def tree(repo, store, query):
    """直接按冻结树的目录项顺序遍历，只保留变动项，返回顺序是 C 前插的倒序。"""
    server = commit(repo, query["server-head"])["root_id"]
    client = commit(repo, query["client-head"])["root_id"] if query.get("client-head") else EMPTY
    ids = []

    def changed(new, old):
        if new in (EMPTY, old):
            return
        obj = fs(store, new)
        if "dirents" not in obj:
            if "dir-only" not in query:
                ids.append(new)
            return
        ids.append(new)
        previous = {entry["name"]: entry["id"] for entry in fs(store, old)["dirents"]}
        for entry in obj["dirents"]:
            changed(entry["id"], previous.get(entry["name"], EMPTY))

    changed(server, client)
    return ids[::-1]


def frames(body, ids, store, status):
    pos, expected, result = 0, 200, []
    for oid in ids:
        if not isinstance(oid, str) or not OID.fullmatch(oid):
            expected = 400
            break
        path = stored("fs", store, oid)
        if not path.is_file():
            expected = 500
            break
        header = body[pos:pos + 44]
        require(len(header) == 44 and header[:40] == oid.encode(), "FS 帧头或请求次序不符")
        size = int.from_bytes(header[40:], "big")
        pos += 44
        data = body[pos:pos + size]
        require(len(data) == size and data == path.read_bytes(), "FS 帧长度或原始压缩数据不符")
        result.append({"id": oid, "size": size, "sha256": digest(data)})
        pos += size
    require(status == expected and pos == len(body), "打包状态或尾随字节不符")
    return result


def expected_items(route, repo, store, spec, oid, symbols):
    if route == "fs-id-list":
        return tree(repo, store, spec["query"])
    if route == "block-map":
        obj = fs(store, oid)
        sizes = [stored("blocks", store, bid).stat().st_size for bid in obj["block_ids"]]
        if oid != EMPTY:
            require(obj["block_ids"] == [symbols["enc_block"]] and obj["size"] == 47 and sizes == [48],
                    "密文映射和文件或块的实际大小不符")
        return sizes
    require(route in ("check-fs", "check-blocks"), "未核对的读取路由")
    ids = spec["json"]
    if not isinstance(ids, list):
        return []
    kind = "fs" if route == "check-fs" else "blocks"
    return [obj for obj in ids if isinstance(obj, str) and OID.fullmatch(obj) and (kind != "fs" or obj != EMPTY)
            and not stored(kind, store, obj).is_file()]


def accessible(body, heads, owner, *, owned=False):
    grants = OWNER_GRANTS if owned else GRANTS
    expected = {}
    for rid, oid in heads.items():
        obj = commit(rid, oid)
        name = obj["repo_name"]
        if name in grants:
            kind, permission = grants[name]
            expected[rid] = {"version": obj["version"], "id": rid, "head_commit_id": oid, "name": name,
                             "mtime": obj["ctime"], "permission": permission, "type": kind,
                             "owner": "Organization" if not owned and name == "public" else owner}
    rows = json.loads(body)
    require(len(rows) == len(expected) == len(grants) and {r["id"]: r for r in rows} == expected
            and compact(rows) == body, "可访问库的去重、归属、分支、授权或序列化不符")
    return rows


def base64url(value):
    return urlsafe_b64encode(value).rstrip(b"=")


def decode(segment):
    data = urlsafe_b64decode(segment + b"=" * (-len(segment) % 4))
    require(base64url(data) == segment, "通知编码不符")
    return data


def notification(body, repo, user, span):
    token = json.loads(body)["jwt_token"].encode("ascii")
    require(body == b'{"jwt_token":"' + token + b'"}', "通知响应字段或格式不符")
    header, payload, signature = token.split(b".")
    header_bytes, raw = decode(header), decode(payload)
    meta = json.loads(header_bytes)
    require(meta == {"alg": "HS256", "typ": "JWT"} and compact(meta) == header_bytes, "通知头不符")
    key = os.environ["JWT_PRIVATE_KEY"].encode()
    expected = hmac.digest(key, header + b"." + payload, "sha256")
    require(hmac.compare_digest(decode(signature), expected), "通知签名不符")
    claims = json.loads(raw)
    expires = claims["exp"]
    require(type(expires) is int and span[0] <= expires - LIFETIME <= span[1]
            and claims == {"repo_id": repo, "username": user, "exp": expires}
            and compact(claims) == raw, "通知库、用户、有效期或字段不符")
    # 保留原有字段次序、编码和字节长度，只去掉已核验的两个动态值。
    field = b'"exp":' + str(expires).encode()
    stable = raw.replace(field, b'"exp":' + b"0" * len(str(expires)), 1)
    normalized = body.replace(token, b".".join((header, base64url(stable), b"_" * len(signature))))
    return normalized, claims | {"exp": "<72h>"}, expires


def history(step, case, value):
    if "history" not in step:
        return
    spec = step["http"]
    headers = {k.lower(): [str(case["size"])] for k in spec.get("response_headers", [])}
    if spec.get("response") == "status":
        value = None
    elif field := spec.get("sort_json_by"):
        value = sorted(value, key=lambda obj: obj[field])
    observed = {"status": case["status"], "headers": headers, "body": value}
    case["historical_match"] = observed == step["history"]["http"]


def exchange(step, payload):
    symbols, heads, views = (payload[k] for k in ("symbols", "heads", "views"))
    name = step["name"]
    spec = substitute(step["http"], symbols)
    path = spec["path"].format_map(symbols)
    parts = path.split("/")
    route = parts[1]
    if route == "repo":
        route = parts[2] if parts[2] == "head-commits-multi" else parts[3]
    alias = step["http"].get("headers", {}).get(access.TOKEN, "$")[1:]
    expected = next((code for code, names in ERRORS.items() if name in names), 200)
    if alias == "private_sync":
        expected = 403
    if route in ("permission-check", "commit"):
        # 沿用同步访问对提交原字节、HEAD 和库事件的核对。旧 status 只比较状态码。
        status_only = spec.get("response") == "status"
        original = {k: v for k, v in step.items() if k != "history"} if status_only else step
        case, record, event = access.exchange(original, symbols, heads, views, payload["owners"])
        require(case["status"] == expected, "权限或提交状态不符")
        if status_only:
            history(step, case, None)
        record["normalized_sha256"] = case["raw"]
        return case, record, event

    repo = spec["query"]["repo_id"] if route == "accessible-repos" else parts[2]
    store = views.get(repo, (repo, "/"))[0]
    raw = request(spec, path)
    start = clocks()
    wire = access.fetch(raw)
    end = clocks()
    span = window(start, end)
    double = not alias and route != "head-commits-multi"
    status, body = parse(wire, double)
    case = {"method": spec["method"], "route": route, "request": sha(canonical(step["http"])),
            "status": status, "size": len(body), "responses": 2 if double else 1}
    record = {"request_sha256": digest(raw), "wire_sha256": digest(wire), "window": span, "clocks": [start, end]}
    value = event = None
    if double:
        expected = 400
    elif route == "jwt-token" and not payload["notification"]:
        expected = 404
    if expected != 200:
        require(status == expected and not body, f"应返回空正文和 {expected}，实际 {status}，正文 {len(body)} 字节")
    elif name in ("no-server-tree", "bad-client-tree"):
        field = "server" if name == "no-server-tree" else "client"
        require(status == 400 and body == f"Invalid {field}-head parameter.\n".encode(), "无效分支的错误响应不符")
    elif route == "pack-fs":
        case["frames"] = value = frames(body, spec["json"], store, status)
    else:
        require(status == 200, f"意外的读取状态 {status}")
        if route == "jwt-token":
            body, value, record["jwt_exp"] = notification(body, repo, payload["owners"][alias], span)
            case["jwt"] = value
            wire = wire.split(b"\r\n\r\n", 1)[0] + b"\r\n\r\n" + body
        elif route == "block":
            bid = parts[-1]
            require(body == stored("blocks", store, bid).read_bytes() and hashlib.sha1(body).hexdigest() == bid
                    and bid == symbols["enc_block"] and len(body) == 48, "块归属、密文或块长不符")
            case["block"] = bid
            value = {"size": len(body), "sha256": digest(body)}
            event = {"msg_type": "sync-file-download", "user_name": payload["owners"][alias],
                     "repo_id": store, "bytes": len(body)}
        elif route == "accessible-repos":
            value = accessible(body, heads, symbols["owner"], owned=name == "owner-accessible")
            case["permissions"] = [[row["id"], row["type"], row["permission"]] for row in value]
        elif route == "head-commits-multi":
            value = json.loads(body)
            require(value == {rid: heads[rid] for rid in spec["json"] if rid in heads} and compact(value) == body,
                    "批量分支与 master 不符")
            case["heads"] = value
        else:
            value = expected_items(route, repo, store, spec, parts[-1], symbols)
            require(body == compact(value), "读取列表内容、顺序或序列化不符")
            case["items"] = value
    case["raw"] = record["normalized_sha256"] = digest(wire)
    case["body_sha256"] = digest(body)
    history(step, case, value)
    return case, record, event
