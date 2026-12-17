"""仅在当前隔离服务内发请求。中途暂停以便读回吊销已提交的状态。"""

from http.client import HTTPConnection
import json
import os
from pathlib import Path
import select
import sqlite3
import sys


def send(token, repo, route, peer=None):
    conn = HTTPConnection("127.0.0.1", 8082, timeout=15)
    if peer is not None:
        route += f"&client_id={peer}&client_name=late"
    conn.request("GET", f"/repo/{repo}/{route}",
                 headers={"Seafile-Repo-Token": token, "Connection": "close"})
    return conn


def finish(conn):
    try:
        response = conn.getresponse()
        response.read()
        return response.status
    finally:
        conn.close()


PERMISSION = "permission-check/?op=download"


def run(payload):
    repo, user = payload["repo"], payload["user"]
    if "read" in payload:
        return {name: [finish(send(token, repo, "commit/HEAD")), finish(send(token, repo, PERMISSION))]
                for name, token in payload["read"].items()}

    token, peer = payload["token"], payload["peer"]
    if payload["case"] == "keep":
        return finish(send(token, repo, PERMISSION, peer))

    from ccnet_probe import call
    from read_rpc_matrix import client_for, require

    client = client_for(payload["pid"])
    group = None
    if payload["sqlite"]:
        path = Path(os.environ["CCNET_CONF_DIR"]) / "GroupMgr/groupmgr.db"
        group = sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)
        group.execute("BEGIN EXCLUSIVE")
    try:
        conn = send(token, repo, PERMISSION, peer)
        # SQLite 原版遇锁会提前拒绝。其他情况须证明吊销返回时旧请求还在等待。
        select.select([conn.sock], [], [], 0.12)
        request = (["seafile_delete_repo_tokens_by_peer_id", user, peer] if payload["case"] == "device"
                   else ["seafile_delete_repo_token", repo, token, user])
        _, raw, _ = call(client, request)
        require(client.calls == 1 and client.peer == payload["pid"], "吊销进程或次数不符")
        result = {"rpc": [raw["ret"], raw.get("err_code"), raw.get("err_msg")],
                  "pending": not select.select([conn.sock], [], [], 0)[0]}
        if group is not None:
            path = Path(os.environ["SEAFILE_DATA_DIR"]) / "seafile.db"
            with sqlite3.connect(path.as_uri() + "?mode=ro", uri=True) as db:
                result["middle"] = [db.execute(f"SELECT count(*) FROM {table} WHERE token=?", (token,)).fetchone()[0]
                                    for table in ("RepoUserToken", "RepoTokenPeerInfo")]
        print(json.dumps(result), flush=True)
        require(sys.stdin.readline().strip() == "release", "缺少吊销后的读回信号")
    finally:
        if group is not None:
            group.rollback()
            group.close()
    return finish(conn)


if __name__ == "__main__":
    try:
        print(json.dumps(run(json.loads(sys.stdin.readline()))))
    except Exception as exc:
        sys.exit(type(exc).__name__)
