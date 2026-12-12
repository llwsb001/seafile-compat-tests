"""在服务容器内用一次真实的 Python 客户端调用同时采集原文和解码。"""

from contextlib import closing, contextmanager, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import sys

import ccnet_probe as cc
from read_rpc_matrix import MatrixError, canonical, client_for, require, sha


@contextmanager
def sqlite_lock():
    path = Path(os.environ["SEAFILE_DATA_DIR"]) / "seafile.db"
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True, timeout=0)) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        finally:
            conn.rollback()


def run(payload):
    client = client_for(payload["pid"])
    calls = []
    if payload.get("lock"):
        require(len(payload["requests"]) == 1 and payload["inspect"], "持锁时只能测试一个写入")
    with sqlite_lock() if payload.get("lock") else nullcontext():
        for request in payload["requests"]:
            # 原版装饰器也能发送 v3 缺参请求，直接复用本次调用的原文。
            text, raw, decoded = cc.call(client, request)
            calls.append({"method": request[0], "request": sha(canonical(request)),
                          "raw": sha(text), "decoded": sha(canonical(decoded)),
                          "ret": raw["ret"], "error": raw.get("err_code")})
        require(client.peer == payload["pid"] and len(calls) == client.calls > 0, "连接或调用次数不符")
        return {"calls": calls, "inspect": cc.inspect_sqlite(payload.get("inspect", {}))}


if __name__ == "__main__":
    try:
        body = json.load(sys.stdin)
        report = run(body)
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
    print(canonical(report))
