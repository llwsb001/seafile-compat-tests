"""运行在锁定客户端镜像中。每个写请求只在当前实例执行一次。"""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

import read_rpc_matrix as rpc
from read_rpc_matrix import canonical, require, sha

DB_PATHS = {
    "seafile.db": ("SEAFILE_DATA_DIR", "seafile.db"),
    "usermgr.db": ("CCNET_CONF_DIR", "PeerMgr/usermgr.db"),
    "groupmgr.db": ("CCNET_CONF_DIR", "GroupMgr/groupmgr.db"),
}
LISTS = {"get_emailusers", "search_emailusers", "get_superusers", "get_emailusers_in_list",
         "get_groups", "get_group_members", "seafile_list_repo_tokens_by_email"}


def seed(client, secret):
    owner = "owner@example.test"
    for key in ("owner", "reader", "member", "writer", "guest", "disabled"):
        require(client.add_emailuser(key + "@example.test", secret, int(key == "owner"),
                                     int(key != "disabled")) == 0, "身份用户造数失败")
    parent = client.create_group("Department", owner, None, -1)
    child = client.create_group("Team", owner, None, parent)
    unrelated = client.create_group("Unrelated", owner, None, 0)
    require(min(parent, child, unrelated) > 0, "群组造数失败")
    for name in ("reader", "member"):
        require(client.group_add_member(child, owner, name + "@example.test") == 0, "成员造数失败")
    north = client.create_org("Example North", "example-north", owner)
    south = client.create_org("Example South", "example-south", owner)
    require(min(north, south) > 0 and client.add_org_user(north, "reader@example.test", 0) == 0,
            "组织造数失败")
    return {"groups": [parent, child, unrelated], "orgs": [north, south]}


def call(client, request):
    from pysearpc import SearpcError
    from pysearpc.client import SearpcObjEncoder

    method, *args = request
    previous = client.calls
    try:
        typed = {"ret": getattr(client, method)(*args)}
    except SearpcError as exc:
        typed = {"error": str(exc)}
    require(client.calls == previous + 1 and canonical(client.request) == canonical(request),
            "客户端实际请求不符")
    decoded = json.loads(json.dumps(typed, cls=SearpcObjEncoder))
    text = client.response
    raw = json.loads(text)
    require(set(raw) in ({"ret"}, {"ret", "err_code", "err_msg"}), "请求未注册或响应结构不符")
    if method in LISTS:
        rpc.OBJECT_LISTS.add(method)
    require(canonical(decoded) == canonical(rpc.expected_decoded(method, raw)), "客户端解码与原文不符")
    return text, raw, decoded


def added_fields(text, raw, typed, start, aliases, *, changed):
    """只放行新用户的随机盐散列和注册微秒数。核对同用户的跨调用关联。"""
    rows = raw["ret"] if isinstance(raw["ret"], list) else [raw["ret"]]
    require(len(rows) == 1 and rows[0]["id"] == 103 and rows[0]["email"] == "added@example.test",
            "未读到新账号")
    row = rows[0]
    stamp, stored = row["ctime"], row["password"]
    require(type(stamp) is int and start <= stamp <= time.time_ns() // 1000, "创建时间不是本次调用的微秒值")
    require(aliases.setdefault("created", stamp) == stamp, "账号创建时间变化")
    require(re.fullmatch(r"PBKDF2SHA256\$10000\$[0-9a-f]{64}\$[0-9a-f]{64}", stored), "新账号存储格式不符")
    old = aliases.setdefault("first", stored)
    require((old != stored) == changed, "状态变更或改密后的口令字段不符")
    require(text.count(stored) == text.count(str(stamp)) == 1, "动态字段数量不符")
    text = text.replace(stored, "<generated>").replace(str(stamp), "0")
    decoded = typed["ret"][0] if isinstance(typed["ret"], list) else typed["ret"]
    decoded.update(ctime=0, password="<generated>")
    return text


def inspect_sqlite(queries):
    result = {}
    for key, spec in queries.items():
        env, relative = DB_PATHS[spec.get("database", "seafile.db")]
        uri = (Path(os.environ[env]) / relative).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            rows = conn.execute(spec["sql"], spec["params"]).fetchall()
            result[key] = sha(canonical(rows))
    return result


def run(payload):
    client = rpc.client_for(payload["pid"])
    if "seed" in payload:
        return seed(client, payload["seed"])
    aliases, cases = {}, []
    start = time.time_ns() // 1000
    for step in payload["steps"]:
        method = step["request"][0]
        try:
            text, raw, typed = call(client, step["request"])
            if step.get("microsecond_fields"):
                text = added_fields(text, raw, typed, start, aliases, changed=method == "search_emailusers")
            if "expect" in step:
                require(raw == {"ret": step["expect"]}, "预期返回值不符")
            cases.append({"name": step["name"], "method": method,
                          "request": sha(canonical(step["request"])), "raw": sha(text),
                          "decoded": sha(canonical(typed))})
        except Exception as exc:
            reason = str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__
            raise rpc.MatrixError(f"{step['name']} {reason}") from None
    require(client.peer == payload["pid"] and len(cases) == client.calls, "调用数或连接不符")
    return {"cases": cases, "inspect": inspect_sqlite(payload.get("inspect", {}))}


if __name__ == "__main__":
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
    print(canonical(result))
