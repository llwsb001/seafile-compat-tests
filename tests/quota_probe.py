"""在服务容器中核对实际配置，用同一次原版客户端调用采集原文和解码。"""

import hashlib
import json
import os
from pathlib import Path
import sys

import ccnet_probe as cc
from read_rpc_matrix import MatrixError, canonical, client_for, require, sha

cc.LISTS.add("list_user_quota_usage")


def run(payload):
    config = Path(os.environ["SEAFILE_CENTRAL_CONF_DIR"]) / "seafile.conf"
    require(hashlib.sha256(config.read_bytes()).hexdigest() == payload["config_sha256"], "实际配置文件不符")
    client = client_for(payload["pid"])
    cases = []
    for step in payload["steps"]:
        request = step["request"]
        try:
            # v5 标为 raw_only 的五个空参数也能由原版装饰器原样发送。
            text, raw, typed = cc.call(client, request)
            if "expect" in step:
                require(canonical(raw) == canonical(step["expect"]), "配额响应与预期不符")
            cases.append({"name": step["name"], "method": request[0], "request": sha(canonical(request)),
                          "raw": sha(text), "decoded": sha(canonical(typed)), "error": raw.get("err_code")})
        except Exception as exc:
            reason = str(exc) if isinstance(exc, MatrixError) else type(exc).__name__
            raise MatrixError(f"{step['name']} {reason}") from None
    require(client.peer == payload["pid"] and client.calls == len(cases) > 0, "进程或调用次数不符")
    return {"cases": cases, "inspect": cc.inspect_sqlite(payload["inspect"])}


if __name__ == "__main__":
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
    print(canonical(result))
