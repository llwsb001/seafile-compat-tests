"""在锁定客户端容器中只发送一次请求，保留同一次响应的原文和解码证据。"""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

import ccnet_probe as cc
from read_rpc_matrix import CLIENT, MatrixError, canonical, client_for, require, sha


def state(paths):
    root = Path("/tmp/seaf")
    storage = root / "seafile-data/storage"
    objects = {p.relative_to(storage).as_posix(): hashlib.sha256(p.read_bytes()).hexdigest()
               for p in storage.rglob("*") if p.is_file()}
    databases = {}
    for name, relative in paths.items():
        with closing(sqlite3.connect((root / relative).as_uri() + "?mode=ro", uri=True)) as conn:
            databases[name] = sha(canonical(list(conn.iterdump())))
    return {"storage": sha(canonical(objects)), "sqlite": sha(canonical(databases)) if paths else None}


def call(client, request, raw_only, timed):
    begin = int(time.time())
    if raw_only:
        text = client.call_remote_func_sync(json.dumps(request))
        raw, typed = json.loads(text), None
    else:
        text, raw, typed = cc.call(client, request)
    end = int(time.time())
    require(client.calls == 1 and canonical(client.request) == canonical(request), "实际请求或发送次数不符")
    original, stamp = sha(text), None
    if timed:
        stamp = raw["ret"]["ctime"]
        require(type(stamp) is int and stamp == typed["ret"]["ctime"], "消息时间或解码不符")
        # 只在原始字节中替换 ctime 数字，保留键顺序、空格和消息转义。
        text, count = re.subn(r'("ctime"\s*:\s*)' + str(stamp) + r'(?=[\s,}])',
                              r'\g<1>"<unix-seconds>"', text)
        require(count == 1, "时间字段数不符")
        raw["ret"]["ctime"] = typed["ret"]["ctime"] = "<unix-seconds>"
        require(canonical(json.loads(text)) == canonical(raw), "时间替换影响了消息内容")
    return {
        "case": {"method": client.request[0], "request": sha(canonical(client.request)),
                 "raw": sha(text), "json": sha(canonical(raw)), "error": raw.get("err_code"),
                 "decoded": None if raw_only else sha(canonical(typed))},
        "window": [begin, end], "ctime": stamp, "original_sha256": original,
    }


def run(payload):
    config = Path(os.environ["SEAFILE_CENTRAL_CONF_DIR"]) / "seafile.conf"
    require(hashlib.sha256(config.read_bytes()).hexdigest() == payload["config_sha256"], "实际配置不符")
    require(hashlib.sha256(Path(CLIENT).read_bytes()).hexdigest() == payload["client_sha256"], "客户端版本不符")
    if not payload["paths"]:
        for key, expected in (("HOST", "127.0.0.1"), ("PORT", "3306"), ("CCNET_DB_NAME", "ccnet_db"),
                              ("SEAFILE_DB_NAME", "seafile_db")):
            require(os.environ["SEAFILE_MYSQL_DB_" + key] == expected, "实际 MySQL 配置不符")
    before = state(payload["paths"])
    client = client_for(payload["pid"])
    result = call(client, payload["request"], payload["raw_only"], payload["timed"])
    require(client.peer == payload["pid"], "socket 进程不符")
    require(state(payload["paths"]) == before, "调用改变了业务库或存储对象")
    return {**result, **before, "peer": client.peer}


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
