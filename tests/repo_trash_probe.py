"""在锁定镜像内记录一次真实请求和原始响应，读取同一副本的 SQLite 快照。"""

import hashlib
import json
import os
from pathlib import Path
import sys
import time

from ccnet_probe import inspect_sqlite
from first_file_probe import sqlite_rows
from read_rpc_matrix import CLIENT, MatrixError, canonical, client_for, require, sha


def run(payload):
    from pysearpc import SearpcError
    from pysearpc.client import SearpcObjEncoder

    exe = Path("/proc") / str(payload["pid"]) / "exe"
    config = Path(os.environ["SEAFILE_CENTRAL_CONF_DIR"]) / "seafile.conf"
    require(os.readlink(exe) == payload["binary"] and hashlib.sha256(exe.read_bytes()).hexdigest() == payload["sha256"],
            "进程路径或摘要不符")
    require(config.read_text() == payload["config"] and
            hashlib.sha256(Path(CLIENT).read_bytes()).hexdigest() == payload["client_sha256"], "配置或原客户端不符")
    if "inspect" in payload:
        return {"rows": sqlite_rows(payload["queries"]), "inspect": inspect_sqlite(payload["inspect"])}
    client = client_for(payload["pid"])
    calls = []
    for item in payload["batch"]:
        method, *args = item["request"]
        if method == "seafile_post_file":
            require(hashlib.sha256(Path(args[1]).read_bytes()).hexdigest() == payload["sample"], "写入样本不符")
        if item.get("wait_seconds"):
            time.sleep(item["wait_seconds"])
        begin = int(time.time())
        # empty_repo_trash_by_owner 在原客户端的第二次声明按 object 解码。
        # 保留实际解码值，交宿主与冻结的 python 和 raw 分别核对。
        try:
            decoded = {"ret": getattr(client, method)(*args)}
        except SearpcError as error:
            decoded = {"error": str(error)}
        end = int(time.time())
        require(client.calls == len(calls) + 1 and canonical(client.request) == canonical(item["request"]),
                "客户端请求或调用次数不符")
        calls.append({"request": sha(canonical(client.request)), "text": client.response,
                      "typed": json.loads(json.dumps(decoded, cls=SearpcObjEncoder)), "window": [begin, end],
                      "rows": sqlite_rows(payload["queries"]) if payload["queries"] else None,
                      "inspect": inspect_sqlite(item.get("inspect", {}))})
    require(client.peer == payload["pid"], "连接对端不符")
    return calls


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
