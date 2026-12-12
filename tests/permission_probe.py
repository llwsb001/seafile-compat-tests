"""在容器内通过核实过的单一连接执行权限 RPC。"""

import json
import sys

import read_rpc_matrix as rpc
from read_rpc_matrix import MatrixError, canonical, client_for, require, sha


def run(payload):
    client = client_for(payload["pid"])
    rpc.OBJECT_LISTS.add("list_dir_with_perm")
    results = []
    for step in payload["cases"]:
        request = step["request"]
        method = request[0]
        try:
            text, decoded = client.read(request)
            raw = json.loads(text)
            require(set(raw) in ({"ret"}, {"ret", "err_code", "err_msg"}), "响应未注册或结构不符")
            require(canonical(decoded) == canonical(rpc.expected_decoded(method, raw)), "原客户端解码异常")
            if "raw" in step:
                require(raw == step["raw"], "与冻结授权或撤销结果不符")
            if "error" in step:
                require(raw.get("err_msg") == step["error"], "错误分支不符")
            if "entries" in step:
                require("err_code" not in raw, "目录查询失败")
                entries = raw["ret"] or []
                require([(e["obj-name"], e["permission"]) for e in entries] ==
                        [tuple(e) for e in step["entries"]], "目录名称、权限或分页顺序不符")
                require([e["obj-name"] for e in entries if e["is-shared"]] == step.get("shared", []),
                        "目录共享标志不符")
            results.append({"name": step["name"], "method": method, "request": sha(canonical(request)),
                            "raw": sha(text), "decoded": sha(canonical(decoded)), "error": raw.get("err_code")})
        except Exception as exc:
            reason = str(exc) if isinstance(exc, MatrixError) else type(exc).__name__
            raise MatrixError(f"{step['name']} {reason}") from None
    require(client.peer == payload["pid"] and client.calls == 2 * len(results), "客户端连接或调用次数不符")
    return results


if __name__ == "__main__":
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
    print(canonical(result))
