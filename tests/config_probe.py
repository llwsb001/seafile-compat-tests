"""在锁定客户端容器内只执行一次请求，同时记录原始和解码结果。"""

import json
import sys

import ccnet_probe as cc
from read_rpc_matrix import MatrixError, canonical, client_for, require, sha


def run(payload):
    client = client_for(payload["pid"])
    cases = []
    for step in payload["steps"]:
        request = step["request"]
        try:
            if step.get("raw_only"):
                text = client.call_remote_func_sync(json.dumps(request))
                raw, typed = json.loads(text), None
                require(canonical(client.request) == canonical(request), "原始请求不一致")
            else:
                text, raw, typed = cc.call(client, request)
            if "expect" in step:
                require(raw == {"ret": step["expect"]}, "未触发预期配置行为")
            if "raw_expect" in step:
                require(raw == step["raw_expect"], "原始返回值不符")
            cases.append({"name": step["name"], "method": request[0], "request": sha(canonical(request)),
                          "raw": sha(text), "decoded": None if typed is None else sha(canonical(typed))})
        except Exception as exc:
            reason = str(exc) if isinstance(exc, MatrixError) else type(exc).__name__
            raise MatrixError(f"{step['name']} {reason}") from None
    require(client.peer == payload["pid"] and client.calls == len(cases), "连接或调用数不符")
    return {"cases": cases, "inspect": cc.inspect_sqlite(payload.get("inspect", {}))}


if __name__ == "__main__":
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
    print(canonical(result))
