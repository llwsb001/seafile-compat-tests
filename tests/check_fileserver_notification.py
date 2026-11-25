#!/usr/bin/env python3
# /// script
# dependencies = ["websocket-client==1.8.0"]
# ///
"""Verify notifications emitted by real SQLite fileserver HTTP writes."""

import argparse
from base64 import urlsafe_b64decode
from contextlib import closing, contextmanager
from hashlib import sha1
import hmac
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Thread
import time

import websocket
from check_fileserver_sync_client import expect, head
from compare_fileserver import FIXTURE_JWT_KEY, HOST, configure, http_request, reserve_port, running_fileserver
from compare_permissions import load_scenarios, prepare, read_json
from compare_share_writes import check, server, substitute


EVENT_CHANNEL = "seaf_server.event"
OWNER = "owner@example.test"


def http(port, method, path, *, body=None, headers=None):
    with closing(HTTPConnection(HOST, port, timeout=8)) as connection:
        connection.request(method, path, body=body, headers=headers or {})
        with connection.getresponse() as response:
            return response.status, response.read()


def stop(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


@contextmanager
def notification_process(binary, root, port, key):
    logfile = root / f"notification-{port}.log"
    env = {**os.environ, "JWT_PRIVATE_KEY": key, "SEAFILE_LOG_TO_STDOUT": "true",
           "NOTIFICATION_SERVER_HOST": HOST, "NOTIFICATION_SERVER_PORT": str(port),
           "NOTIFICATION_SERVER_SQLITE_GROUP_DB": str(root / "ccnet/GroupMgr/groupmgr.db")}
    with logfile.open("w") as log, subprocess.Popen(
        [str(binary), "-c", str(root), "-l", "-"], env=env, stdout=log, stderr=subprocess.STDOUT,
    ) as process:
        try:
            deadline = time.monotonic() + 8
            while time.monotonic() < deadline and process.poll() is None:
                try:
                    status, response = http(port, "GET", "/ping")
                except ConnectionRefusedError:
                    time.sleep(0.05)
                    continue
                check("通知进程就绪", [200, {"ret": "pong"}], [status, json.loads(response)])
                break
            else:
                raise ValueError(f"通知进程启动失败\n{logfile.read_text()[-4000:]}")
            yield
        finally:
            stop(process)


def verify_publisher(token):
    def decode(part):
        return urlsafe_b64decode(part + "=" * (-len(part) % 4))

    scheme, token = token.split(" ", 1)
    header, payload, signature = token.split(".")
    check("通知发布授权方案", "Token", scheme)
    check("通知发布 JWT 算法", "HS256", json.loads(decode(header))["alg"])
    digest = hmac.digest(FIXTURE_JWT_KEY, f"{header}.{payload}".encode("ascii"), "sha256")
    if not hmac.compare_digest(digest, decode(signature)):
        raise ValueError("通知发布 JWT 签名不匹配")
    claims = json.loads(decode(payload))
    check("通知发布 JWT claims", ["exp"], sorted(claims))
    if not 298 <= claims["exp"] - int(time.time()) <= 300:
        raise ValueError("通知发布 JWT 有效期不匹配")


@contextmanager
def publisher_probe(destination):
    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = self.rfile.read(int(self.headers["Content-Length"]))
            try:
                auth = self.headers.get("Authorization", "")
                verify_publisher(auth)
                check("通知发布路径", "/events", self.path)
                event = json.loads(body)
                status, _ = http(self.server.destination, "POST", self.path, body=body,
                                 headers={"Authorization": auth, "Content-Type": self.headers["Content-Type"]})
                self.server.received.append((status, event))
            except (KeyError, OSError, ValueError) as error:
                self.server.errors.append(str(error))
                status = 500
            self.send_response(status)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer((HOST, 0), Handler) as proxy:
        proxy.destination, proxy.received, proxy.errors = destination, [], []
        thread = Thread(target=proxy.serve_forever, daemon=True)
        thread.start()
        try:
            yield proxy
        finally:
            proxy.shutdown()
            thread.join()


def subscribe(ws, file_port, repositories):
    payload = []
    for repo, token in repositories.items():
        status, response = http(file_port, "GET", f"/repo/{repo}/jwt-token", headers={"Seafile-Repo-Token": token})
        check("通知订阅令牌 HTTP 状态", 200, status)
        payload.append({"id": repo, "jwt_token": json.loads(response)["jwt_token"]})
    sentinel = "00000000-0000-0000-0000-000000000000"
    payload.append({"id": sentinel, "jwt_token": "invalid-fixture-token"})
    ws.send(json.dumps({"type": "subscribe", "content": {"repos": payload}}))
    check("WebSocket 订阅就绪并拒绝无效令牌", {"type": "jwt-expired", "content": {"repo_id": sentinel}},
          json.loads(ws.recv()))


def assert_events(rpc, ws, proxy, changes=(), *, status=200):
    expected = [{"repo_id": repo, "commit_id": oid} for repo, oid in changes]
    messages = [{"type": "repo-update", "content": change} for change in expected]
    check("通知 HTTP 探针错误", [], proxy.errors)
    check("外部 /events 响应及顺序", [[status, message] for message in messages],
          [[code, message] for code, message in proxy.received])
    proxy.received.clear()
    for change in expected:
        event = expect(rpc, "pop_event", EVENT_CHANNEL)
        check("进程内事件类型及顺序", change | {"msg_type": "repo-update"}, json.loads(event["content"]))
        if abs(event["ctime"] - int(time.time())) > 3:
            raise ValueError("进程内事件 ctime 超出预期")
    check("无额外进程内事件", None, expect(rpc, "pop_event", EVENT_CHANNEL))
    if status == 200:
        check("WebSocket 推送内容及顺序", messages, [json.loads(ws.recv()) for _ in messages])
    ws.settimeout(0.15)
    try:
        ws.recv()
    except websocket.WebSocketTimeoutException:
        pass
    else:
        raise ValueError("WebSocket 收到额外事件")
    finally:
        ws.settimeout(5)


def upload(port, token, filename, content):
    boundary = "seafile-notification-fixture"
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="parent_dir"\r\n\r\n/\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
            'Content-Type: application/octet-stream\r\n\r\n').encode("ascii")
    body += content + f"\r\n--{boundary}--\r\n".encode("ascii")
    return http(port, "POST", f"/upload-api/{token}", body=body,
                headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})[0]


def assert_unchanged(root, repo, initial, rpc, ws, proxy):
    check("失败请求后的分支", initial, head(root, repo))
    assert_events(rpc, ws, proxy)


def replay_uploads(root, rpc, ws, file_port, proxy, repo):
    token = expect(rpc, "seafile_web_get_access_token", repo, '{"parent_dir":"/"}', "upload", OWNER, 0)
    initial = head(root, repo)
    content = b"notification storage fault fixture\n"
    shard = root / "data/storage/blocks" / repo / sha1(content).hexdigest()[:2]
    shard.parent.mkdir(parents=True, exist_ok=True)
    shard.write_text("stand-in for an unavailable object directory", encoding="utf-8")
    check("对象落盘失败", 500, upload(file_port, token, "unavailable.txt", content))
    assert_unchanged(root, repo, initial, rpc, ws, proxy)
    shard.rename(root / "blocked-shard.txt")

    db_path = root / "data/seafile.db"
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("CREATE TRIGGER notice_reject_info BEFORE UPDATE ON RepoInfo "
                   "BEGIN SELECT RAISE(ABORT, 'notification rollback fixture'); END")
    check("分支与元数据事务回滚", 500, upload(file_port, token, "rollback.txt", b"rollback fixture\n"))
    assert_unchanged(root, repo, initial, rpc, ws, proxy)
    with closing(sqlite3.connect(db_path)) as db, db:
        db.execute("DROP TRIGGER notice_reject_info")

    check("普通上传", 200, upload(file_port, token, "stored.txt", b"notification fixture\n"))
    updated = head(root, repo)
    if updated == initial:
        raise ValueError("普通写入后主分支没有更新")
    assert_events(rpc, ws, proxy, [(repo, updated)])
    return token, updated


def replay_merge(profile, root, rpc, ws, file_port, proxy, token):
    symbols = profile["symbols"] | {"token": token}
    repo = symbols["repo"]
    requests = {item["name"]: item["http"] for phase in ("steps", "after_restart")
                for item in profile[phase] if "http" in item}
    def step(name):
        result = http_request(file_port, substitute(requests[name], symbols), symbols)["http"]
        check(name, 200, result["status"])
        return result["body"]

    for name in ("left-put-commit", "retry-fs-transfer", "left-put-block", "fast-forward-first"):
        step(name)
    check("快进分支", symbols["left_commit_id"], head(root, repo))
    assert_events(rpc, ws, proxy, [(repo, symbols["left_commit_id"])])
    for name in ("right-put-commit", "right-recv-fs", "right-put-block", "merge-second-from-old-head"):
        step(name)
    merged = head(root, repo)
    status, raw = http(file_port, "GET", f"/repo/{repo}/commit/{merged}", headers={"Seafile-Repo-Token": token})
    check("读取合并提交", 200, status)
    commit = json.loads(raw)
    check("合并提交父引用", [symbols["left_commit_id"], symbols["right_commit_id"]],
          [commit["parent_id"], commit["second_parent_id"]])
    assert_events(rpc, ws, proxy, [(repo, symbols["right_commit_id"]), (repo, merged)])


def run(fixtures, core, fileserver, notifier):
    profile = read_json(fixtures / "sync-write.json")["profiles"]["transfer-and-concurrent-publication"]
    v2 = fixtures.parent / "v2"
    snapshot, _ = load_scenarios(v2, profile["snapshot"])
    ports = set()
    good, reject, file_port = (reserve_port(ports) for _ in range(3))
    key = FIXTURE_JWT_KEY.decode("ascii")
    with TemporaryDirectory(prefix="sf-notif-", dir="/tmp") as temp:
        root = Path(temp) / "server"
        prepare(v2, snapshot, root)
        configure(root, file_port, go=True, overrides=profile["config"])
        with notification_process(notifier, root, good, key), notification_process(notifier, root, reject, "different-fixture-key"), publisher_probe(good) as proxy:
            env = {"ENABLE_GO_FILESERVER": "true", "ENABLE_NOTIFICATION_SERVER": "true", "JWT_PRIVATE_KEY": key,
                   "INNER_NOTIFICATION_SERVER_URL": f"http://{HOST}:{proxy.server_port}"}
            with server(core, root, env_overrides=env, extra_args=("--enable-management-rpcs",)) as (rpc, endpoint):
                with running_fileserver(fileserver, root, endpoint.parent, file_port, {**os.environ, **env}), closing(
                    websocket.create_connection(f"ws://{HOST}:{good}/", timeout=5),
                ) as ws:
                    repo = expect(rpc, "seafile_create_repo", "Notification fixture", "synthetic", OWNER, None, 0, None, None)
                    assert_events(rpc, ws, proxy)
                    merge_repo = profile["symbols"]["repo"]
                    sync_tokens = {item: expect(rpc, "seafile_generate_repo_token", item, OWNER) for item in (repo, merge_repo)}
                    subscribe(ws, file_port, sync_tokens)
                    web_token, updated = replay_uploads(root, rpc, ws, file_port, proxy, repo)
                    replay_merge(profile, root, rpc, ws, file_port, proxy, sync_tokens[merge_repo])

                    proxy.destination = reject
                    check("接收端拒绝后上传仍成功", 200, upload(file_port, web_token, "rejected-event.txt", b"still persisted\n"))
                    new_head = head(root, repo)
                    if new_head == updated:
                        raise ValueError("接收端拒绝时没有发布分支")
                    assert_events(rpc, ws, proxy, [(repo, new_head)], status=400)
                    log = (endpoint.parent / "fileserver.log").read_text()
                    if "failed to send repo update event: bad response 400" not in log:
                        raise ValueError("fileserver 日志缺少接收端返回 400 的诊断")
    print("SQLite HTTP 写入已验证进程内队列、外部事件 JWT、WebSocket 顺序和失败隔离")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("core", type=Path)
    parser.add_argument("fileserver", type=Path)
    parser.add_argument("notification_server", type=Path)
    args = parser.parse_args()
    try:
        run(args.fixtures.resolve(), args.core.resolve(strict=True), args.fileserver.resolve(strict=True),
            args.notification_server.resolve(strict=True))
    except (KeyError, ValueError, OSError, sqlite3.Error, websocket.WebSocketException) as error:
        parser.exit(1, f"SQLite HTTP 通知验收失败：{error}\n")


if __name__ == "__main__":
    main()
