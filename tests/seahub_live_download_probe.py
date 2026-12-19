"""在隔离副本内经真实 Seahub 登录、创建和删除分享，逐项核对内置下载。"""

from collections import Counter
from contextlib import closing
import hashlib
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
import time
from urllib.parse import quote, urlsplit

PORT = 8082
ACTORS = ("owner", "reader", "member", "guest")
REPOS = {
    "personal": "d0e8d3ca-9855-4f51-a8dc-af711a6638d9",
    "group": "2dc71703-f10e-4d15-ad38-42b7572d97b4",
    "ancestor": "596d6516-9c92-4106-8ff1-1ef808f62be4",
}
NAME = "下载 示例.txt"
PATH = "/" + NAME
LINKS = "/api/v2.1/share-links/"
CALLBACKS = "downloads.log"
INTERNAL = "/api/v2.1/internal/"
ERRORS = {403: b"Permission denied.\n", 404: b"Link does not exist.\n"}


class DownloadError(ValueError):
    """只输出固定错误和步骤名。"""


def require(ok, message):
    if not ok:
        raise DownloadError(message)


def content(alias):
    return f"Seahub download\n{alias}\n文件内容\n".encode()


def file_id(alias):
    body = content(alias)
    obj = {"block_ids": [hashlib.sha1(body).hexdigest()], "size": len(body), "type": 1, "version": 1}
    return hashlib.sha1(json.dumps(obj, sort_keys=True).encode()).hexdigest()


def expected_cases(snapshot):
    require(snapshot in ("granted", "revoked"), "未知快照")
    cases = [{"name": "login-" + actor, "actor": actor, "method": "login", "status": 200} for actor in ACTORS]
    shared = 200 if snapshot == "granted" else 403
    for actor, alias, status in (
        ("owner", "personal", 200), ("guest", "personal", 403), ("reader", "personal", shared),
        ("member", "group", shared), ("member", "ancestor", shared),
    ):
        cases.append({"name": actor + "-" + alias, "method": "repo", "actor": actor,
                      "library": alias, "status": status})
    for name, method, actor, status in (
        ("create-link", "create", "owner", 200), ("public-download", "link", "anonymous", 200),
        ("delete-link", "delete", "owner", 200), ("removed-link", "link", "anonymous", 404),
    ):
        cases.append({"name": name, "method": method, "actor": actor, "library": "personal", "status": status})
    return cases


def observe_callbacks():
    """仅在 Django 服务进程观察内部请求的固定路由，不读取请求正文和凭据。"""
    from django.core.signals import request_started

    routes = {(f"{INTERNAL}repos/{rid}/check-access/", ""): alias for alias, rid in REPOS.items()}
    routes[INTERNAL + "check-share-link-access/", "type=file"] = "link"

    def started(sender, environ, **kwargs):
        path = environ["PATH_INFO"]
        if path.startswith(INTERNAL):
            key = (path, environ["QUERY_STRING"])
            label = routes.get(key, "unknown") if environ["REQUEST_METHOD"] == "POST" else "unknown"
            with Path(CALLBACKS).open("a") as stream:
                print(label, file=stream)

    request_started.connect(started, weak=False)


def shares(database):
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute("SELECT username,repo_id,path,s_type,token FROM share_fileshare").fetchall()


def create_link(hub, database, owner):
    rid = REPOS["personal"]
    status, result, _, _ = hub.request(LINKS, token=owner, fields={"repo_id": rid, "path": PATH})
    require(status == 200, f"创建分享状态 {status}")
    link = result["token"]
    require(re.fullmatch("[0-9a-f]{20}", link) and result["repo_id"] == rid and result["path"] == PATH
            and result["obj_id"] == file_id("personal") and result["is_dir"] is False
            and result["is_expired"] is False and result["permissions"]["can_download"] is True
            and urlsplit(result["download_link"]).path.endswith("/f/" + link + "/")
            and shares(database) == [("owner@example.test", rid, PATH, "f", link)], "分享信息或落库不符")
    return link


def delete_link(hub, database, owner, link):
    with closing(HTTPConnection(hub.HOST, hub.HUB_PORT, timeout=10)) as conn:
        conn.request("DELETE", LINKS + link + "/", headers={"Authorization": "Token " + owner,
                                                           "Accept": "application/json"})
        with conn.getresponse() as response:
            require(response.status == 200 and response.headers.get_content_type() == "application/json"
                    and json.loads(response.read()) == {"success": True} and not shares(database), "删除分享失败")


def download(host, case, tokens, link):
    alias, actor = case["library"], case["actor"]
    public = case["method"] == "link"
    if public:
        path, auth = "/f/" + link + "/", ""
    else:
        path = f"/repos/{REPOS[alias]}/files/{quote(NAME)}/?op=download"
        auth = "Authorization: Token " + tokens[actor] + "\r\n"
    request = (f"GET {path} HTTP/1.1\r\nHost: {host}:{PORT}\r\nUser-Agent: Seahub-fixture\r\n"
               f"{auth}Connection: close\r\n\r\n")
    with socket.create_connection((host, PORT), timeout=20) as sock:
        sock.sendall(request.encode("ascii"))
        wire = bytearray()
        while data := sock.recv(8192):
            wire.extend(data)
            require(len(wire) <= 16384, "下载响应过大")
    return verify_response(case, bytes(wire))


def verify_response(case, wire):
    head, sep, body = wire.partition(b"\r\n\r\n")
    line, *lines = head.decode("ascii").split("\r\n")
    status, alias = case["status"], case["library"]
    reason = {200: "OK", 403: "Forbidden", 404: "Not Found"}[status]
    observed = int(line.split()[1])
    require(sep and line == f"HTTP/1.1 {status} {reason}", f"下载状态 {observed}，预期 {status}")
    headers = {k.lower(): v for k, v in (line.split(": ", 1) for line in lines)}
    require(len(headers) == len(lines) and headers["content-length"] == str(len(body)), "响应头重复或长度不符")
    if status == 200:
        scope = "public" if case["method"] == "link" else "private"
        require(headers["etag"] == file_id(alias) and headers["cache-control"] == scope + ", no-cache"
                and headers["content-disposition"].startswith("attachment") and body == content(alias),
                "文件标识、缓存头、附件或正文不符")
    else:
        require(body == ERRORS[status] and not {"etag", "content-disposition"} & headers.keys(),
                "拒绝正文或响应头不符")
    normalized = ("\r\n".join([f"HTTP/1.1 {status}", *(f"{k}: {v}" for k, v in sorted(headers.items()))])
                  + "\r\n\r\n").encode("ascii") + body
    return {"raw_sha256": hashlib.sha256(normalized).hexdigest(), "body_sha256": hashlib.sha256(body).hexdigest(),
            "size": len(body)}


def stats(client, case, start):
    """成功下载需收到且只收到一条统计消息，拒绝不能留下统计。"""
    from ccnet_probe import call
    from zip_tasks_probe import clocks, normalize_event, window

    deadline, polls = time.monotonic() + 5, 0
    while True:
        response = call(client, ["pop_event", "seaf_server.stats"])
        if case["status"] != 200:
            require(response[1] == {"ret": None}, "拒绝后出现下载统计")
            return polls
        if response[1]["ret"] is not None:
            break
        require(response[1] == {"ret": None} and time.monotonic() < deadline, "下载统计未到达")
        polls += 1
        time.sleep(.02)
    public = case["method"] == "link"
    expected = {"repo_id": REPOS[case["library"]], "bytes": case["size"],
                "msg_type": "link-file-download" if public else "web-file-download",
                "user_name": ("owner" if public else case["actor"]) + "@example.test"}
    normalized = normalize_event(response, expected, window(start, clocks()), expected["repo_id"])
    case["stats_sha256"] = hashlib.sha256(normalized[0].encode()).hexdigest()
    return polls


def replay(snapshot, database):
    import seahub_probe as hub
    from ccnet_probe import call
    from read_rpc_matrix import client_for
    from zip_tasks_probe import clocks

    pid = json.loads((database.parent / "identity.json").read_text())["peer_pid"]
    client = client_for(pid)
    hub.require(not hub.accounts(database) and not shares(database), "Seahub 初始状态不为空")
    tokens, callbacks, polls = {}, [], {}
    cases = expected_cases(snapshot)
    counts = Counter()
    link = None
    for case in cases:
        method = case["method"]
        try:
            if method == "login":
                hub.login(case["actor"], tokens)
            elif method == "create":
                link = create_link(hub, database, tokens["owner"])
            elif method == "delete":
                delete_link(hub, database, tokens["owner"], link)
            else:
                start = clocks()
                case.update(download(hub.HOST, case, tokens, link))
                callbacks.append("link" if method == "link" else case["library"])
                require((database.parent / CALLBACKS).read_text().splitlines() == callbacks, "真实回调次序不符")
                polls[case["name"]] = stats(client, case, start)
                counts["allowed" if case["status"] == 200 else "denied"] += 1
            counts[method] += 1
        except Exception as exc:
            reason = str(exc) if isinstance(exc, (DownloadError, hub.ProbeError)) else type(exc).__name__
            raise hub.ProbeError(case["name"] + " " + reason) from None
    hub.require(call(client, ["pop_event", "seaf_server.stats"])[1] == {"ret": None} and client.peer == pid,
                "统计消息残留或服务端不符")
    users = hub.accounts(database)
    hub.require(users == sorted(actor + "@example.test" for actor in ACTORS) and not shares(database),
                "登录用户或分享终态不符")
    return {"cases": cases, "polls": polls, "counts": dict(counts),
            "effects": {"accounts": len(set(users)), "credentials": len(users), "links": 0,
                        "stats": sum("stats_sha256" in case for case in cases)}}


def run(payload):
    import seahub_probe as hub
    from c_identity import listeners

    pid = payload["pid"]
    require(os.environ["SITE_ROOT"] == "/" and listeners(Path("/proc") / str(pid),
            Path(hub.DATA) / "seafile.sock", PORT), "站点、回环地址或监听进程不符")
    return {**hub.run(payload, live_download=True), "port": PORT,
            "client_sha256": hashlib.sha256(Path(hub.CLIENT).read_bytes()).hexdigest()}


if __name__ == "__main__":
    import seahub_probe as hub

    try:
        if len(sys.argv) == 1:
            os.execvp("uv", ["uv", "run", "--offline", "--no-project", "--python", hub.PYTHON,
                             "python", __file__, "--probe"])
        require(sys.argv[1:] == ["--probe"], "入口参数不符")
        print(json.dumps(run(json.load(sys.stdin)), sort_keys=True))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, (hub.ProbeError, DownloadError)) else type(exc).__name__)
