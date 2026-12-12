"""在两条独立的原版客户端连接上同时提交，两个新提交均落盘后再释放分支锁。"""

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, nullcontext
import json
import os
from pathlib import Path
import sqlite3
import sys
from threading import Barrier
import time

import first_file_probe as rpc
from read_rpc_matrix import MatrixError, canonical, require


def run(payload):
    requests = payload["requests"]
    require(len(requests) == 2, "并发测试需要两个请求")
    data = Path(os.environ["SEAFILE_DATA_DIR"])
    commits = data / "storage/commits" / requests[0][1]
    barrier = Barrier(2)

    def objects():
        return {p for p in commits.glob("*/*") if len(p.name) == 38}

    def send(request):
        barrier.wait(5)
        return rpc.run({"pid": payload["pid"], "requests": [request]})["calls"][0]

    before = objects()
    lock = closing(sqlite3.connect(data / "seafile.db")) if payload["sqlite"] else nullcontext()
    with ThreadPoolExecutor(max_workers=2) as pool:
        with lock as db:
            if db is not None:
                db.execute("BEGIN IMMEDIATE")
            work = [pool.submit(send, request) for request in requests]
            deadline = time.monotonic() + 5
            while len(objects() - before) < 2 and time.monotonic() < deadline:
                time.sleep(0.01)
            require(len(objects() - before) == 2, "持锁期间未观察到两份待发布提交")
            if db is None:
                # 主机等待本轮对象全部就绪后，释放独立 MySQL 事务。
                Path("/tmp/race-ready-" + str(payload["round"])).touch(exist_ok=False)
        calls = [f.result() for f in work]
    published = sorted(objects() - before)
    require(len(published) == 3, "每轮应生成两个分支提交和一个合并提交")
    return {"calls": calls, "commits": {p.parent.name + p.name: p.read_text() for p in published}}


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
