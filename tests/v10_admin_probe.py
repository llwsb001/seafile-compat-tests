"""在隔离回环内重放 v10 的普通库操作。登录、下载和桌面凭据始终只在当前容器内使用。"""

from contextlib import closing, ExitStack
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import sys
import time
from urllib.parse import urlencode, urlsplit
from uuid import UUID

import seahub_probe as hub
import two_client_probe as desktop
import two_client_relay as relay
from live_notifications_probe import CORE, NOTIFY, executable, file_id, notification_pid
from read_rpc_matrix import client_for
from seafdav_probe import PIPE
from v10_admin_case import AFTER, DESC, DEVICES, FILES, IMPORTS, OWNER, READER, SEED, SINGLE

require = hub.require
ADMIN = "/api/v2.1/admin"
MYSQL_SETTINGS = """
import os
DATABASES = {"default": {
    "ENGINE": "django.db.backends.mysql", "NAME": "seahub_db", "HOST": "127.0.0.1", "PORT": "3306",
    "USER": os.environ["SEAFILE_MYSQL_DB_USER"], "PASSWORD": os.environ["SEAFILE_MYSQL_DB_PASSWORD"],
    "OPTIONS": {"charset": "utf8mb4"},
}}
"""


def mysql_serve(pid):
    """沿用 seahub_probe 的启动检查。MySQL 的普通搜索要从 Django 访问同一实例的业务表。"""
    import django
    from django.conf import settings
    from django.core.management import call_command
    from django.db import connection
    from seafile import rpcclient
    from seaserv import service

    django.setup()
    db = settings.DATABASES["default"]
    require(db["ENGINE"] == "django.db.backends.mysql" and db["HOST"] == hub.HOST
            and db["NAME"] == "seahub_db" and db["PORT"] == "3306"
            and settings.CACHES["default"]["LOCATION"] == f"redis://{hub.HOST}:{hub.REDIS_PORT}"
            and service.seafile_pipe_path == hub.DATA + "/seafile.sock"
            and rpcclient.__file__ == hub.CLIENT, "MySQL Seahub 连接设置不符")
    with connection.cursor() as cursor:
        cursor.execute("SELECT @@server_uuid, DATABASE()")
        uuid, schema = cursor.fetchone()
    require(schema == "seahub_db", "连错 Seahub 库")
    rpc = client_for(pid)
    require(rpc.check_permission(hub.ORIGIN, OWNER) == "rw" and rpc.peer == pid, "Seahub 对端不符")
    call_command("migrate", run_syncdb=True, interactive=False, verbosity=0)
    info = dict(hub_pid=os.getpid(), peer_pid=rpc.peer, client=rpcclient.__file__, mysql_uuid=uuid,
                python=".".join(map(str, sys.version_info[:3])))
    Path("identity.json").write_text(json.dumps(info))
    call_command("runserver", f"{hub.HOST}:{hub.HUB_PORT}", use_reloader=False, use_threading=False)


def api(path, token, fields=None, *, method=None, expected=200):
    headers = {"Accept": "application/json", "Authorization": "Token " + token}
    body = None
    if fields is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(fields).encode()
    with closing(HTTPConnection(hub.HOST, hub.HUB_PORT, timeout=15)) as conn:
        conn.request(method or ("POST" if body else "GET"), path, body, headers)
        with conn.getresponse() as reply:
            raw = reply.read()
            require(reply.status == expected, f"{urlsplit(path).path} 返回 {reply.status}，预期 {expected}")
            if expected == 500:
                return reply.status
            require(reply.headers.get_content_type() == "application/json", "Seahub 响应类型不符")
            return json.loads(raw)


def transfer(repo, token, name, content, *, upload=False):
    args = "upload-link/?p=%2F" if upload else "file/?" + urlencode({"p": "/" + name})
    link = urlsplit(api(f"/api2/repos/{repo}/{args}", token))
    require(link.scheme == "http" and link.netloc == f"{hub.HOST}:{CORE}"
            and not link.query and not link.fragment, "Seahub 文件链接不属于本次核心")
    body, headers = None, {}
    if upload:
        boundary = "seafile-stage6-handoff"
        headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="parent_dir"\r\n\r\n/\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                'Content-Type: application/octet-stream\r\n\r\n').encode()
        body += content + f"\r\n--{boundary}--\r\n".encode()
    with closing(HTTPConnection(hub.HOST, CORE, timeout=15)) as conn:
        conn.request("POST" if upload else "GET", link.path + ("?ret-json=1" if upload else ""), body, headers)
        with conn.getresponse() as reply:
            require(reply.status == 200, f"文件传输返回 {reply.status}")
            data = reply.read()
            if upload:
                item, = json.loads(data)
                require(item["name"] == name and item["size"] == len(content)
                        and item["id"] == file_id(content), "Web 上传回执不符")
            else:
                require(data == content, "Web 下载字节不符")
                return sha256(data).hexdigest()


def read_back(rpc, repo, token, files):
    result = {}
    for name, content in files.items():
        require(rpc.get_file_id_by_path(repo, "/" + name) == file_id(content), "RPC 文件 ID 不符")
        result[name] = transfer(repo, token, name, content)
    return result


def head(rpc, repo):
    row = rpc.get_repo(repo)
    require(row.id == repo and re.fullmatch("[a-f0-9]{40}", row.head_cmmt_id), "库或分支不符")
    return row.head_cmmt_id


def admin_and_browse(rpc, repo, token, reader, heads):
    listing = api(ADMIN + "/libraries/?per_page=100", token)
    ids = [item["id"] for item in listing["repos"]]
    require(ids.count(repo) == 1, "后台列表缺少样本或重复")
    api(ADMIN + "/libraries/", reader, expected=403)
    search = api(ADMIN + "/search-library/?query=v10-work", token)
    require([item["id"] for item in search["repo_list"]] == [repo], "按名检索返回的库不符")
    stats = api(ADMIN + "/sysinfo/", token)
    metrics = {key: stats[key] for key in ("repos_count", "total_files_count", "total_storage")}
    require(all(type(value) is int for value in metrics.values()), "后台统计字段类型不符")
    endpoint = ADMIN + f"/libraries/{repo}/"
    updated = api(endpoint, token, {"name": "v10-renamed", "desc": "v10 description"}, method="PUT")
    heads["rename"] = head(rpc, repo)
    require(updated["name"] == "v10-renamed" and heads["rename"] != heads["before"], "后台改名未发布")
    for status, expected in (("read-only", 403), ("normal", 200)):
        api(endpoint, token, {"status": status}, method="PUT")
        api(f"/api2/repos/{repo}/upload-link/?p=%2F", token, expected=expected)
        require(head(rpc, repo) == heads["rename"], "切换状态改变 head")
    other = rpc.create_repo("v10-transfer", DESC, OWNER, None, 2, None, None)
    api(ADMIN + f"/libraries/{other}/", token, {"owner": READER}, method="PUT")
    require(rpc.get_repo_owner(other) == READER, "转让未生效")
    require(rpc.mkdir_with_parents(repo, "/", "shared/nested", OWNER) == 0, "建立嵌套目录失败")
    heads["nested"] = head(rpc, repo)
    view = rpc.share_subdir_to_user(repo, "/shared", OWNER, READER, "r", "")
    require(len({repo, view, other}) == 3 and all(UUID(v).version == 4 for v in (view, other)), "库标识不符")
    base = f"/api/v2.1/repos/{view}/dir/?p=/"
    nested, = api(base, reader)["dirent_list"]
    require(nested["name"] == "nested" and nested["permission"] == "r"
            and rpc.check_permission(view, READER) == "r", "嵌套共享权限不符")
    api(base + "v10-missing", reader, expected=404)
    api(f"/api/v2.1/repos/{repo}/dir/?p=/", reader, expected=403)
    require(rpc.unshare_subdir_for_user(repo, "/shared", OWNER, READER) == 0
            and rpc.check_permission(view, READER) is None, "撤回共享失败")
    return dict(transfer=other, view=view), dict(admin_list=ids, page=listing["page_info"], nonstaff=403,
        admin_search=[repo], metrics=metrics, renamed=updated["name"], status_upload=[403, 200],
        transfer=READER, nested="r", missing=404, origin=403, revoked=True)


def repo_token_search(repo, token, backend):
    import redis

    key = api(f"/api/v2.1/repos/{repo}/repo-api-tokens/", token,
              {"app_name": "v10-probe", "permission": "r"})["api_token"]
    rows = api("/api/v2.1/via-repo-token/search-files/?q=seed", key)["data"]
    require([item["path"] for item in rows] == ["/seed.md"], "库令牌未精确命中 seed.md")
    expected = 500 if backend == "sqlite" else 200
    with redis.Redis(host=hub.HOST, port=hub.REDIS_PORT, socket_timeout=3) as cache:
        require(not list(cache.scan_iter(match="*REPO_INVISIBLE_PATH*")), "用户搜索未从冷缓存开始")
        response = api("/api/v2.1/search-file/?" + urlencode({"repo_id": repo, "q": "seed"}), token,
                       expected=expected)
        if expected == 200:
            require([item["path"] for item in response["data"]] == ["/seed.md"], "用户搜索未命中 seed.md")
    return dict(repo_token_search=200, path="/seed.md", cold_cache_user_search=expected)


def staged_import(rpc, repo, heads, converge):
    staging = Path("/tmp/seaf/staged-import")
    staging.mkdir(mode=0o700)
    require(staging.stat().st_mode & 0o777 == 0o700, "暂存目录权限不符")
    single, *batch = IMPORTS
    paths = []
    for name, data in IMPORTS.items():
        path = staging / ("single-stage" if name == single else name + ".stage")
        with path.open("xb") as handle:
            handle.write(data)
        paths.append(str(path))
    require(rpc.post_file(repo, paths[0], "/", single, OWNER) == 0, "单文件导入失败")
    single_raw = rpc.response
    heads["single"] = head(rpc, repo)
    intermediate = converge(heads["single"], SINGLE, [heads["single"]])
    # 该方法没有锁定 Python 的同名包装，按原始协议调用一次。
    request = ["seafile_post_multi_files", repo, "/", json.dumps(batch), json.dumps(paths[1:]), OWNER, 0]
    raw = rpc.call_remote_func_sync(json.dumps(request))
    receipt = json.loads(json.loads(raw)["ret"])
    require([(item["name"], item["size"]) for item in receipt] ==
            [(name, len(IMPORTS[name])) for name in batch], "批量导入回执顺序或长度不符")
    require(not hasattr(rpc, request[0]) and [Path(path).read_bytes() for path in paths] == list(IMPORTS.values()),
            "原客户端包装或暂存源内容改变")
    heads["batch"] = head(rpc, repo)
    return dict(single=single_raw, batch=raw), intermediate


def observe_heartbeat():
    # 代理在转发 subscribe 前已更新计数。等待原通知进程的下一次 ping 及桌面 pong，
    # 避免刚看到计数就发布。只窥看帧类型，所有字节仍由原转发器处理。
    forward = relay.forward_frame

    def observed(source, dest, client, server, link):
        first = source.recv(1, socket.MSG_PEEK)
        forward(source, dest, client, server, link)
        if link["subscriptions"] and first:
            opcode = first[0] & 15
            if not client and opcode == 9:
                link["ping"] = True
            if client and opcode == 10 and link.get("ping"):
                link["heartbeat"] = True

    relay.forward_frame = observed


def sync(rpc, repo, heads):
    notify = notification_pid()
    # 代理按库主邮箱和桌面配置名验证订阅。两机均属库主，用不同 ID、端口和工作目录区分。
    relay.REPO = desktop.REPO = repo
    desktop.ACTORS = DEVICES
    observe_heartbeat()
    with ExitStack() as stack:
        clients, tokens = {}, set()
        for label in DEVICES:
            desk = desktop.Desktop(stack, label, None)
            clients[label] = desk
            require(desk.call("set_config", "client_name", "owner") == 0, "桌面名称设置失败")
            desk.relay.actor = "owner"
            code, device, *_ = hub.request("/api2/auth-token/", fields={
                "username": OWNER, "password": "fixture-password", "platform": "linux",
                "device_id": desk.info["device"], "device_name": "owner", "client_version": "9.0.22",
                "platform_version": "",
            })
            require(code == 200, "桌面登录失败")
            info = api(f"/api2/repos/{repo}/download-info/", device["token"])
            token = info["token"]
            require(info["permission"] == "rw" and info["email"] == OWNER and info["repo_id"] == repo
                    and info["repo_name"] == "v10-renamed" and info["head_commit_id"] == heads["seed"]
                    and re.fullmatch("[a-f0-9]{40}", token) and token not in tokens, "桌面克隆来源不符")
            tokens.add(token)
            desk.info["grant_sha256"] = sha256(token.encode()).hexdigest()
            desk.relay.token = token
            require(desk.call("clone", repo, info["repo_version"], info["repo_name"], str(desk.checkout),
                              token, None, None, info["email"], None, 0,
                              json.dumps({"server_url": desk.url, "is_readonly": 0})) == repo, "克隆任务不符")

        def converge(current, expected, updates):
            end = time.monotonic() + 60
            checks = {}
            for name, desk in clients.items():
                while True:
                    require(desk.proc.poll() is None and not desk.relay.error,
                            name + " 桌面或回环异常 " + str(desk.relay.error))
                    if (desk.call("get_repo", repo) and desk.relay.links and desk.relay.links[-1].get("heartbeat")
                            and desk.relay.links[-1]["updates"] == updates
                            and desktop.branches(desk.root) == {"master": current, "local": current}):
                        paths = [p for p in desk.checkout.rglob("*")]
                        require(not any(p.is_symlink() for p in paths), "桌面出现意外链接")
                        dirs = sorted(str(p.relative_to(desk.checkout)) for p in paths if p.is_dir())
                        files = desktop.manifest({str(p.relative_to(desk.checkout)): p.read_bytes()
                                                  for p in paths if p.is_file()})
                        if dirs == ["shared", "shared/nested"] and files == desktop.manifest(expected):
                            checks[name] = dict(head=current, dirs=dirs, files=files)
                            break
                    if time.monotonic() >= end:
                        counts = [(link["subscriptions"], bool(link.get("heartbeat")), len(link["updates"]))
                                  for link in desk.relay.links]
                        raise hub.ProbeError(f"{name} 收敛超时，期望更新次数 {len(updates)}，实际订阅、心跳和更新 {counts}")
                    time.sleep(.1)
            return checks

        clone = converge(heads["seed"], SEED, [])
        receipt, intermediate = staged_import(rpc, repo, heads, converge)
        synced = converge(heads["batch"], FILES, [heads["single"], heads["batch"]])
        require(notification_pid() == notify, "通知服务在回放中被替换")
        return dict(clone=clone, single=intermediate, imported=synced, receipt=receipt, notification_pid=notify,
                    notification_sha256=executable(notify, NOTIFY), desktops={n: d.info for n, d in clients.items()})


def core_listeners(pid):
    """核对当前进程持有的 Unix 与 TCP 监听，并从同一进程读取可执行文件。"""
    from c_identity import listeners

    proc = Path("/proc") / str(pid)
    require(listeners(proc, PIPE, CORE) and Path(PIPE).is_socket(), "核心监听或 RPC 归属不符")
    return dict(pid=pid, binary=os.readlink(proc / "exe"), sha256=sha256((proc / "exe").read_bytes()).hexdigest(),
                socket=PIPE, host=hub.HOST, port=CORE)


def run(payload):
    pid, backend, phase = (payload[key] for key in ("pid", "backend", "phase"))
    repo = payload["repo"]
    before = core_listeners(pid)
    rpc = client_for(pid)
    heads = dict(before=head(rpc, repo))
    require(heads["before"] == payload["head"] and rpc.peer == pid, "启动时远端或 head 不符")
    options = {"observer": f'FILE_SERVER_ROOT = "http://{hub.HOST}:{CORE}"\n'}
    if backend == "mysql":
        options.update(script=__file__, observer=options["observer"] + MYSQL_SETTINGS)
    with hub.session(pid, backend, **options) as (service, _):
        auth = {}
        for actor in ("owner", "reader"):
            hub.login(actor, auth)
            account = api("/api2/account/info/", auth[actor])
            require(account["is_staff"] is (actor == "owner") and account["email"] == actor + "@example.test",
                    "登录账号或管理员角色不符")
        token = auth["owner"]
        result = dict(phase=phase, heads=heads, hub=service,
                      client_sha256=sha256(Path(hub.CLIENT).read_bytes()).hexdigest())
        start = int(time.time())
        if phase == "first":
            refs, admin = admin_and_browse(rpc, repo, token, auth["reader"], heads)
            result.update(refs=refs, admin=admin)
            transfer(repo, token, "seed.md", SEED["seed.md"], upload=True)
            heads["seed"] = head(rpc, repo)
            if backend == "sqlite":
                uri = (Path(hub.DATA) / "seafile.db").as_uri() + "?mode=rw"
                with closing(sqlite3.connect(uri, uri=True, timeout=5)) as writer:
                    writer.execute("BEGIN IMMEDIATE")
                    result["reserved_read"] = read_back(rpc, repo, token, SEED)
                    require(writer.in_transaction and head(rpc, repo) == heads["seed"], "写锁提前释放或 head 改动")
                    writer.rollback()
            result["search"] = repo_token_search(repo, token, backend)
            result["sync"] = sync(rpc, repo, heads)
        else:
            refs = payload["refs"]
        require(rpc.get_repo_owner(refs["transfer"]) == READER and rpc.get_repo_owner(repo) == OWNER
                and rpc.get_repo(repo).name == "v10-renamed" and rpc.get_repo_status(repo) == 0
                and rpc.check_permission(refs["view"], READER) is None
                and rpc.check_permission(repo, READER) is None, "库名、所有者、状态或撤权未持久化")
        result["files"] = read_back(rpc, repo, token, FILES)
        if phase == "takeover":
            for name, content in AFTER.items():
                transfer(repo, token, name, content, upload=True)
            heads["continued"] = head(rpc, repo)
            result["after"] = read_back(rpc, repo, token, {**FILES, **AFTER})
        result.update(window=[start, int(time.time())], head=head(rpc, repo))
        require(result["head"] == list(heads.values())[-1] and len(set(heads.values())) == len(heads),
                "写请求未发布或只读请求改动了分支")
    result["listeners"] = dict(before=before, after=core_listeners(pid))
    return result


if __name__ == "__main__":
    import traceback

    try:
        if len(sys.argv) == 1:
            os.execvp("uv", ["uv", "run", "--offline", "--no-project", "--python", hub.PYTHON,
                             "python", __file__, "--probe"])
        elif sys.argv[1] == "--serve":
            mysql_serve(int(sys.argv[2]))
        else:
            require(sys.argv[1:] == ["--probe"], "启动参数不符")
            print(json.dumps(run(json.load(sys.stdin)), sort_keys=True))
    except Exception as exc:
        trace = [f"{Path(f.filename).name} {f.lineno}" for f in traceback.extract_tb(exc.__traceback__)]
        reason = str(exc) if isinstance(exc, hub.ProbeError) else type(exc).__name__
        sys.exit(f"v10 {' / '.join(trace)}，{reason}")
