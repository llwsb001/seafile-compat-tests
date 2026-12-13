"""仅在单份隔离 MySQL 回放里让来源删除和虚拟库回写同时等待。"""
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
import os
import select
import subprocess
import time
from uuid import UUID


WAITERS = b"""SELECT COUNT(DISTINCT ENGINE_TRANSACTION_ID)
              FROM performance_schema.data_locks WHERE OBJECT_SCHEMA='seafile_db'
              AND OBJECT_NAME IN ('Branch','GCID') AND LOCK_STATUS='WAITING';"""


@contextmanager
def locked(db, origin):
    rid = str(UUID(origin["repo"]))
    if rid != origin["repo"]:
        raise ValueError("来源库 ID 不规范")
    args = ["docker", "exec", "-i", "-e", "MYSQL_PWD", db.container_id, "mysql", "--protocol=TCP",
            "-h127.0.0.1", "-u", db.env["SEAFILE_MYSQL_DB_USER"], "--unbuffered", "--batch",
            "--skip-column-names", "seafile_db"]
    env = {**os.environ, "MYSQL_PWD": db.env["SEAFILE_MYSQL_DB_PASSWORD"]}
    sql = f"START TRANSACTION; SELECT commit_id FROM Branch WHERE repo_id='{rid}' AND name='master' FOR UPDATE;\n"
    with subprocess.Popen(args, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, env=env) as proc:
        try:
            proc.stdin.write(sql.encode())
            proc.stdin.flush()
            if not select.select([proc.stdout], [], [], 10)[0] or proc.stdout.readline().strip() != origin["head"].encode():
                raise RuntimeError("未锁定来源库的预期分支头")
            yield
        finally:
            try:
                proc.communicate(b"ROLLBACK;\n", timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()
                raise
            if proc.returncode != 0:
                raise RuntimeError("来源库持锁事务未正常结束")


def batch(session, change):
    db = session.db
    if db is None or not change.into_view or change.name not in ("move-into-view", "C-move"):
        raise ValueError("双亲回放仅用于 MySQL 来源库移入视图")
    with ThreadPoolExecutor(max_workers=1) as pool:
        with locked(db, session.state.views["origin"]):
            future = pool.submit(session.batch, [change.request()])
            deadline = time.monotonic() + 12
            while int(db._admin(WAITERS)) < 2:
                if future.done():
                    future.result()
                    raise RuntimeError("来源分支仍被锁定时移动已经返回")
                if time.monotonic() >= deadline:
                    raise TimeoutError("未观察到删除与回写同时等待来源分支")
                time.sleep(0.05)
        # 显式回滚后才等待 RPC 结束。调用方还要复算两条分支和最终双亲对象。
        return future.result()
