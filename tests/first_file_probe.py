"""只在隔离的原版客户端容器中运行，单次 RPC 同时取得响应原文与解码。"""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3
import sys
import time

import ccnet_probe as cc
from read_rpc_matrix import MatrixError, canonical, client_for, require, sha

INPUT = Path("/tmp/first-file-input")


def sqlite_rows(queries):
    path = Path(os.environ["SEAFILE_DATA_DIR"]) / "seafile.db"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.execute("BEGIN")
        return {name: conn.execute(sql).fetchall() for name, sql in queries.items()}


def run(payload):
    calls = []
    if payload["requests"]:
        client = client_for(payload["pid"])
        if payload.get("input"):
            with INPUT.open("xb") as stream:
                stream.write(bytes.fromhex(payload["input"]))
        try:
            for request in payload["requests"]:
                begin = int(time.time())
                text, _, typed = cc.call(client, request)
                end = int(time.time())
                calls.append({"request": sha(canonical(request)), "text": text, "typed": typed,
                              "window": [begin, end]})
        finally:
            if payload.get("input"):
                INPUT.unlink(missing_ok=True)
        require(client.calls == len(calls) and client.peer == payload["pid"], "调用次数或 socket 对端不符")
    return {"calls": calls, "rows": sqlite_rows(payload["queries"]) if payload.get("queries") else None}


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
