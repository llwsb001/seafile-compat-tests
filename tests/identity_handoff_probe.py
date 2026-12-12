"""在隔离容器中单次调用原客户端。仅返回摘要、令牌别名和本次比对所需的临时指纹。"""

import hashlib
import json
import os
from pathlib import Path
import sys


def run(payload):
    import ccnet_probe as cc
    import sync_token_probe as tokens
    from read_rpc_matrix import canonical, client_for, require, sha

    config = Path(os.environ["SEAFILE_CENTRAL_CONF_DIR"]) / "seafile.conf"
    require(hashlib.sha256(config.read_bytes()).hexdigest() == payload["config_sha256"], "实际配置不符")
    client = client_for(payload["pid"])
    cc.LISTS.add(tokens.BY_REPO)
    step = payload["step"]
    request = step["request"]
    text, raw, decoded = cc.call(client, request)
    require(client.peer == payload["pid"] and client.calls == 1, "进程或调用次数不符")
    require(set(raw) == {"ret"}, "交接调用返回错误")
    labels, issued = [], None
    if request[0] in (tokens.ISSUE, tokens.BY_REPO, tokens.BY_USER):
        text, labels, issued = tokens.normalized(step, payload["aliases"], text, raw, decoded)
    # 原帧只替换令牌，保留字段顺序、空格及列表顺序。JSON 与解码另核对冻结值。
    case = {"method": request[0], "request": sha(canonical(client.request)), "raw": sha(text),
            "json": sha(canonical(json.loads(text))), "decoded": sha(canonical(decoded)), "tokens": labels}
    result = {"case": case, "issued": issued}
    if payload["sqlite"]:
        result["inspect"] = cc.inspect_sqlite(payload["inspect"])
        result["rows"] = tokens.sqlite_rows(Path(os.environ["SEAFILE_DATA_DIR"]) / "seafile.db")
    return result


if __name__ == "__main__":
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        # 客户端异常可能携带参数或业务值。诊断只保留异常类型。
        sys.exit(type(exc).__name__)
    print(json.dumps(result))
