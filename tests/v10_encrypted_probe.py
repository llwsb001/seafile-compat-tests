"""在断网核心容器中运行原版 Seahub、Python 客户端与桌面 daemon。"""

from contextlib import closing, ExitStack
from hashlib import sha1, sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import sys
import time
from urllib.parse import urlencode, urlsplit

import live_notifications_probe as live
from read_rpc_matrix import client_for
import seahub_probe as hub
import two_client_probe as desktop
import two_client_relay as relay
from v10_encrypted_data import FILES, NAME, OWNER

require = hub.require
OLD = "old synthetic v10 password"
NEW = "new synthetic v10 password"


def request(path, auth, fields=None, *, method="POST", expected=200):
    headers = {"Accept": "application/json", "Authorization": "Token " + auth, "Content-Type": "application/json"}
    with closing(HTTPConnection(hub.HOST, hub.HUB_PORT, timeout=30)) as conn:
        conn.request(method, path, json.dumps(fields).encode(), headers)
        with conn.getresponse() as reply:
            mime = reply.headers.get_content_type()
            require(reply.status == expected and (mime == "application/json" or (expected == 500 and mime == "text/html")),
                    f"Seahub {method} 状态 {reply.status}，预期 {expected}")
            raw = reply.read()
            if expected != 200:
                require(raw, "Seahub 拒绝时返回空内容")
                return dict(status=reply.status, mime=mime, sha256=sha256(raw).hexdigest())
            return json.loads(raw)


def transfer(repo, auth, name, *, upload=False):
    data = FILES[name]
    body, headers = None, {}
    if upload:
        link = "upload-link/?p=%2F"
        boundary = "v10-encrypted-file"
        headers["Content-Type"] = f"multipart/form-data; boundary={boundary}"
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="parent_dir"\r\n\r\n/\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                'Content-Type: application/octet-stream\r\n\r\n').encode()
        body += data + f"\r\n--{boundary}--\r\n".encode()
    else:
        link = "file/?" + urlencode({"p": "/" + name})
    status, url, *_ = hub.request(f"/api2/repos/{repo}/{link}", token=auth)
    require(status == 200 and isinstance(url, str), f"Seahub 文件链接返回 {status}")
    addr = urlsplit(url)
    require(addr.scheme == "http" and addr.netloc == f"{hub.HOST}:{live.CORE}"
            and not addr.query and not addr.fragment, "文件链接未指向本次核心")
    with closing(HTTPConnection(hub.HOST, live.CORE, timeout=45)) as conn:
        conn.request("POST" if upload else "GET", addr.path + ("?ret-json=1" if upload else ""), body, headers)
        with conn.getresponse() as reply:
            require(reply.status == 200, f"文件传输返回 {reply.status}")
            result = reply.read()
    if upload:
        row, = json.loads(result)
        require(row["name"] == name and row["size"] == len(data), "上传回执不符")
    else:
        require(result == data, "下载内容不符")


class SyncOnly(relay.Handler):
    """本回放未配置通知，桌面在反向代理的通知入口收到 404。"""

    def forward(self):
        if self.path == "/notification/ping" and self.command == "GET":
            require(relay.owns_connection(self.server.pid, self.client_address, self.server.server_port),
                    "客户端连接与进程不符")
            self.send_error(404)
            return
        super().forward()


def head(rpc, repo):
    row = rpc.get_repo(repo)
    require(row.id == repo and row.name == NAME and row.encrypted and row.enc_version == 2
            and re.fullmatch("[0-9a-f]{40}", row.head_cmmt_id), "库或加密格式不符")
    return row.head_cmmt_id


def clone(rpc, repo, actor, password):
    # 同一合成库主通过两个独立设备登录。设备名只用于标识不同的本地配置和目录。
    status, auth, *_ = hub.request("/api2/auth-token/", fields={
        "username": OWNER, "password": "fixture-password", "platform": "linux", "platform_version": "",
        "device_id": desktop.device(actor), "device_name": actor, "client_version": "9.0.22"})
    require(status == 200, f"设备登录返回 {status}")
    status, info, *_ = hub.request(f"/api2/repos/{repo}/download-info/", token=auth["token"])
    row = rpc.get_repo(repo)
    require(status == 200 and info["permission"] == "rw" and info["email"] == OWNER
            and info["repo_id"] == repo and info["repo_version"] == 1 and info["repo_name"] == NAME
            and info["enc_version"] == 2 and info["magic"] == row.magic and info["random_key"] == row.random_key,
            "实际下载信息与库或权限不符")
    desktop.REPO = relay.REPO = repo
    with ExitStack() as stack:
        desk = desktop.Desktop(stack, actor, info["token"])
        desk.relay.RequestHandlerClass = SyncOnly
        before = head(rpc, repo)
        task = desk.call("clone", repo, info["repo_version"], NAME, str(desk.checkout), info["token"],
                         password, info["magic"], OWNER, info["random_key"], 2,
                         json.dumps({"server_url": desk.url, "is_readonly": 0}))
        require(task == repo, "克隆任务库不符")

        def wait(label, check):
            end = time.monotonic() + 90
            while True:
                require(desk.proc.poll() is None and not desk.relay.error, label + " 桌面进程或回环转发异常")
                if check():
                    return
                require(time.monotonic() < end, label + " 超时")
                time.sleep(.1)

        upload = actor == "owner"
        files = {} if upload else dict(list(FILES.items())[:2])
        wait("克隆", lambda: any(t["repo-id"] == repo and t["state"] == "done"
                                for t in desk.call("get_clone_tasks")) and desk.synced(before, files))
        if upload:
            files["sealed.txt"] = FILES["sealed.txt"]
            (desk.checkout / "sealed.txt").write_bytes(files["sealed.txt"])
            wait("桌面上传", lambda: (current := head(rpc, repo)) != before and desk.synced(current, files))
        after = head(rpc, repo)
        require((after != before) == upload and desk.synced(after, files), "桌面分支未收敛")
        report = dict(**desk.info, before=before, after=after, files=desktop.tree(desk.checkout),
                      issued=sha256(info["token"].encode()).hexdigest())
    require(not desk.relay.error, "桌面异常断开")
    return report


def snapshot(rpc, repo, count):
    files = {}
    for name in list(FILES)[:count]:
        oid = rpc.get_file_id_by_path(repo, "/" + name)
        blocks = rpc.list_file_blocks(repo, oid, 0, 0).splitlines()
        require(len(blocks) > 1 if name == "sealed.txt" else len(blocks) == 1, "加密块数量不符")
        digests = []
        for block in blocks:
            require(re.fullmatch("[0-9a-f]{40}", block), "块 ID 格式不符")
            raw = (Path(hub.DATA) / "storage/blocks" / repo / block[:2] / block[2:]).read_bytes()
            require(sha1(raw).hexdigest() == block and len(raw) % 16 == 0 and raw != FILES[name],
                    "块内容与 ID 或密文长度不符")
            digests.append(dict(id=block, sha256=sha256(raw).hexdigest(), size=len(raw)))
        files[name] = dict(id=oid, blocks=digests, sha256=sha256(FILES[name]).hexdigest())
    return files


def unlock(route, auth, password):
    request(route, auth, {"password": password})


def write(rpc, repo, auth, route):
    material = rpc.generate_magic_and_random_key(2, repo, OLD)
    fields = dict(name=NAME, enc_version=2, repo_id=repo, magic=material.magic, random_key=material.random_key)
    created = request("/api2/repos/", auth, fields)
    row = rpc.get_repo(repo)
    require((created["repo_id"], created["encrypted"], created["enc_version"]) == (repo, 1, 2)
            and (row.magic, row.random_key) == (material.magic, material.random_key), "未保存建库材料")
    initial = head(rpc, repo)
    duplicate = request("/api2/repos/", auth, dict(fields, name=NAME + "-duplicate"), expected=500)
    require(head(rpc, repo) == initial, "重复库 ID 改动分支")
    unlock(route, auth, OLD)
    original = clone(rpc, repo, "owner", OLD)
    sealed = snapshot(rpc, repo, 1)
    transfer(repo, auth, "sealed.txt")
    before = head(rpc, repo)
    wrong = request(route, auth, {"old_password": "wrong synthetic password", "new_password": NEW},
                    method="PUT", expected=403)
    require(head(rpc, repo) == before and snapshot(rpc, repo, 1) == sealed, "改密拒绝后内容发生变化")
    request(route, auth, {"old_password": OLD, "new_password": NEW}, method="PUT")
    rotated = head(rpc, repo)
    require(rotated != before and snapshot(rpc, repo, 1) == sealed, "改密未发布或更换了密文块")
    expired = request(route, auth, {"password": OLD}, expected=400)
    unlock(route, auth, NEW)
    transfer(repo, auth, "sealed.txt")
    transfer(repo, auth, "after-password.txt", upload=True)
    fresh = clone(rpc, repo, "reader", NEW)
    require(original["before"] == initial and original["after"] == before and fresh["after"] != rotated,
            "新旧客户端克隆的版本不符")
    return dict(heads=[initial, before, rotated, fresh["after"]], desktops=[original, fresh],
                codes=dict(create=200, duplicate=duplicate, wrong_change=wrong, change=200, old_unlock=expired))


def core_listeners(pid):
    from c_identity import listeners
    from seafdav_probe import PIPE

    proc = Path("/proc") / str(pid)
    require(listeners(proc, PIPE, live.CORE), "同一核心必须持有 RPC 监听且只在 127.0.0.1:8082 监听 TCP")
    exe = proc / "exe"
    return dict(pid=pid, binary=os.readlink(exe), sha256=sha256(exe.read_bytes()).hexdigest(),
                socket=PIPE, http=dict(host=live.HOST, port=live.CORE))


def run(payload):
    pid, repo, phase = payload["pid"], payload["repo"], payload["phase"]
    start = int(time.time())
    initial = core_listeners(pid)
    rpc = client_for(pid)
    observer = f'FILE_SERVER_ROOT = "http://{hub.HOST}:{live.CORE}"\n'
    with hub.session(pid, payload["backend"], observer=observer) as (service, _):
        auth = {}
        for actor in ("owner", "guest"):
            hub.login(actor, auth)
        token = auth["owner"]
        route = f"/api/v2.1/repos/{repo}/set-password/"
        count = 3 if phase == "verify" else 2
        if phase == "write":
            result = write(rpc, repo, token, route)
        else:
            before = head(rpc, repo)
            require(before == payload["head"] and snapshot(rpc, repo, count) == payload["files"],
                    "上一步的提交或密文未保留")
            result = dict(heads=[])
            if phase == "migrate":
                require(rpc.upgrade_repo_pwd_hash_algorithm(repo, OWNER, NEW, "pbkdf2_sha256", "2000") == 0
                        and rpc.response == '{"ret":0}', "摘要升级未成功")
                result["heads"].append(head(rpc, repo))
                require(result["heads"] != [before], "摘要升级未推进分支")
            else:
                require(rpc.is_passwd_set(repo, OWNER) == 0, "重启后口令缓存未清空")
            row = rpc.get_repo(repo)
            require(row.pwd_hash_algo == "pbkdf2_sha256" and row.pwd_hash_params == "2000"
                    and not row.magic and re.fullmatch("[0-9a-f]{64}", row.pwd_hash), "新摘要未生效")
            unlock(route, token, NEW)
            require(rpc.is_passwd_set(repo, OWNER) == 1, "未能重新解锁")
            if phase == "handoff":
                for name in list(FILES)[:2]:
                    transfer(repo, token, name)
                transfer(repo, token, "c-continued.txt", upload=True)
                result["heads"].append(head(rpc, repo))
                count += 1
        require(rpc.get_repo_owner(repo) == OWNER and rpc.check_permission(repo, OWNER) == "rw"
                and rpc.check_permission(repo, "guest@example.test") is None
                and hub.request(f"/api2/repos/{repo}/", token=auth["guest"])[0] == 403, "库权限不符")
        files = snapshot(rpc, repo, count)
        status, entries, root, permission = hub.request(f"/api2/repos/{repo}/dir/?p=/", token=token)
        require(status == 200 and permission == "rw" and root == rpc.get_dir_id_by_path(repo, "/")
                and [(e["type"], e["name"], e["id"], e["size"], e["permission"], e["modifier_email"])
                     for e in entries] == [("file", name, files[name]["id"], len(FILES[name]), "rw", OWNER)
                                           for name in sorted(files)], "网页目录、内容或权限不符")
        result.update(root=root, permissions=dict(owner=permission, guest=403))
        for name in files:
            transfer(repo, token, name)
        require(rpc.peer == service["peer_pid"] == pid, "原版调用方连接到了其他进程")
        result.update(head=head(rpc, repo), files=files, hub=service, window=[start, int(time.time())],
                      client_sha256=sha256(Path(hub.CLIENT).read_bytes()).hexdigest())
    result["listeners"] = dict(before=initial, after=core_listeners(pid))
    return result


if __name__ == "__main__":
    import traceback
    try:
        if len(sys.argv) == 1:
            os.execvp("uv", ["uv", "run", "--offline", "--no-project", "--python", hub.PYTHON,
                             "python", __file__, "--probe"])
        require(sys.argv[1:] == ["--probe"], "入口参数不符")
        print(json.dumps(run(json.load(sys.stdin)), sort_keys=True))
    except Exception as exc:
        trace = [f"{Path(f.filename).name} {f.lineno}" for f in traceback.extract_tb(exc.__traceback__)]
        reason = str(exc) if isinstance(exc, (hub.ProbeError, live.ProbeError)) else type(exc).__name__
        sys.exit(f"加密库步骤 {' / '.join(trace)}，{reason}")
