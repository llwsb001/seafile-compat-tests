"""在原版客户端容器内复用连接，捕获每次调用的时间窗和即时 SQLite 行。"""

import hashlib
import json
import os
from pathlib import Path
import sys
import time

import ccnet_probe as cc
from first_file_probe import sqlite_rows
from read_rpc_matrix import CLIENT, MatrixError, canonical, client_for, require, sha


def run(payload):
    exe = Path("/proc") / str(payload["pid"]) / "exe"
    config = Path(os.environ["SEAFILE_CENTRAL_CONF_DIR"]) / "seafile.conf"
    require(os.readlink(exe) == payload["binary"] and hashlib.sha256(exe.read_bytes()).hexdigest() == payload["sha256"],
            "实际进程与工厂不符")
    require(config.read_text() == payload["config"], "服务配置不符")
    require(hashlib.sha256(Path(CLIENT).read_bytes()).hexdigest() == payload["client_sha256"], "客户端摘要不符")
    client = client_for(payload["pid"])
    calls = []
    for request in payload["requests"]:
        begin = int(time.time())
        text, _, typed = cc.call(client, request)
        end = int(time.time())
        calls.append({"request": sha(canonical(client.request)), "text": text, "typed": typed,
                      "window": [begin, end], "rows": sqlite_rows(payload["queries"]) if payload["queries"] else None})
    require(client.calls == len(calls) and client.peer == payload["pid"], "调用次数或 socket 对端不符")
    return calls


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
