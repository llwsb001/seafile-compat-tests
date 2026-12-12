"""在原版客户端容器中执行分享回放。记录同一次调用的响应原文和 Python 解码。"""

import json
import sys

import ccnet_probe as cc
from read_rpc_matrix import MatrixError, canonical, client_for, require, sha

cc.DB_PATHS["orgmgr.db"] = ("CCNET_CONF_DIR", "OrgMgr/orgmgr.db")
cc.LISTS.update("""
    seafile_list_share_repos seafile_list_repo_shared_to get_shared_users_by_repo
    seafile_list_repo_shared_group get_group_repos_by_owner get_group_repos_by_user
    seafile_get_repos_by_group list_inner_pub_repos list_inner_pub_repos_by_owner
    org_get_shared_users_by_repo get_org_group_repos_by_user
    seafile_get_shared_users_for_subdir seafile_get_shared_groups_for_subdir
""".split())


def unregistered(client, request, raw_only):
    """v5 有一条仅发原始帧的请求。其余未注册方法也核对原客户端异常。"""
    from pysearpc import SearpcError

    method, *args = request
    require(callable(getattr(client, method)), "缺少原版 Python 声明")
    typed = None
    if raw_only:
        client.call_remote_func_sync(json.dumps(request))
    else:
        try:
            getattr(client, method)(*args)
        except SearpcError as exc:
            typed = {"error": str(exc)}
        require(typed == {"error": f"cannot find function {method}."}, "未注册方法的解码异常不符")
    require(canonical(client.request) == canonical(request), "未注册方法的实际请求不符")
    raw = json.loads(client.response)
    require(raw == {"err_code": 500, "err_msg": f"cannot find function {method}."}, "未注册方法响应不符")
    return client.response, raw, typed


def run(payload):
    client = client_for(payload["pid"])
    cases = []
    for step in payload["steps"]:
        request = step["request"]
        try:
            if step.get("missing"):
                text, raw, typed = unregistered(client, request, step.get("raw_only", False))
            else:
                text, raw, typed = cc.call(client, request)
            if "expect" in step:
                require(canonical(raw) == canonical(step["expect"]), "原始响应与预期不符")
            if "count" in step:
                require("err_code" not in raw and len(raw["ret"] or []) == step["count"], "列表条数不符")
            if "python" in step:
                require(canonical(typed) == canonical(step["python"]), "Python 解码与冻结结果不符")
            cases.append({"name": step["name"], "method": request[0], "request": sha(canonical(request)),
                          "raw": sha(text), "json": sha(canonical(raw)), "error": raw.get("err_code"),
                          "decoded": None if typed is None else sha(canonical(typed))})
        except Exception as exc:
            reason = str(exc) if isinstance(exc, MatrixError) else type(exc).__name__
            raise MatrixError(f"{step['name']} {reason}") from None
    require(client.peer == payload["pid"] and client.calls == len(cases), "进程或客户端调用次数不符")
    return {"cases": cases, "inspect": cc.inspect_sqlite(payload.get("inspect", {}))}


if __name__ == "__main__":
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
    print(canonical(result))
