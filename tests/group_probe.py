"""群组和组织的隔离原版客户端。写操作只发一次。"""

import json
import re
import sys
import time

import ccnet_probe as cc
from read_rpc_matrix import MatrixError, canonical, client_for, require, sha

cc.DB_PATHS["orgmgr.db"] = ("CCNET_CONF_DIR", "OrgMgr/orgmgr.db")
cc.LISTS.update("""
    get_all_groups get_ancestor_groups get_top_groups get_child_groups get_descendants_groups
    list_all_departments search_groups get_members_with_prefix search_group_members get_groups_members
    get_group_repos_by_user get_all_orgs get_orgs_by_user get_org_emailusers get_org_groups
    get_org_groups_by_user get_org_top_groups
""".split())


def normalize(text, raw, decoded, clock):
    """仅对本轮新建的群组和组织核实动态时间，保留已有行及所有字段的原始序列化。"""
    value = raw.get("ret")
    if "err_code" in raw or not value or not isinstance(value, (dict, list)):
        return text
    pairs = zip(value, decoded["ret"], strict=True) if isinstance(value, list) else [(value, decoded["ret"])]
    for item, typed in pairs:
        if not isinstance(item, dict):
            continue
        if "group-name" in item and type(item.get("id")) is int and item["id"] > 3:
            key, field = f"group-{item['id']}", "timestamp"
        elif "org-name" in item and item.get("org-id", 0) > 2:
            key, field = f"org-{item['org-id']}", "ctime"
        else:
            continue
        stamp = item[field]
        require(type(stamp) is int and clock["start"] <= stamp <= time.time_ns() // 1000, "创建时间越界")
        require(clock.setdefault(key, stamp) == stamp, "同一行的时间在读取或重启后变化")
        pattern = rf'("{field}"\s*:\s*){stamp}(?=[,}}])'
        text, count = re.subn(pattern, r"\g<1>0", text, count=1)
        require(count == 1, "未定位到原始时间字段")
        typed[field] = 0
    return text


def run(payload):
    client = client_for(payload["pid"])
    clock = payload["clock"]
    clock.setdefault("start", time.time_ns() // 1000)
    cases, captured = [], {}
    for step in payload["steps"]:
        request = step["request"]
        try:
            text, raw, typed = cc.call(client, request)
            if "capture" in step:
                require(type(raw["ret"]) is int and raw["ret"] > 3, "创建测试群组失败")
                captured[step["capture"]] = raw["ret"]
            text = normalize(text, raw, typed, clock)
            cases.append({"name": step["name"], "method": request[0],
                          "request": sha(canonical(request)), "raw": sha(text), "decoded": sha(canonical(typed))})
        except Exception as exc:
            reason = str(exc) if isinstance(exc, MatrixError) else type(exc).__name__
            raise MatrixError(f"{step['name']} {reason}") from None
    require(client.peer == payload["pid"] and client.calls == len(cases), "连接或调用数不符")
    return {"cases": cases, "clock": clock, "captured": captured,
            "inspect": cc.inspect_sqlite(payload.get("inspect", {}))}


if __name__ == "__main__":
    try:
        output = run(json.load(sys.stdin))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
    print(canonical(output))
