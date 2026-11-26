#!/usr/bin/env python3
"""Exercise real Seahub and two pinned clients across one SQLite C/Go/C handoff."""

import argparse
from contextlib import closing, contextmanager, ExitStack
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import Request, urlopen

from check_fileserver_sync_client import await_condition, expect, head, running_client
from compare_fileserver import FIXTURE_JWT_KEY, await_http, configure, running_fileserver
from compare_permissions import load_scenarios, prepare
from compare_share_writes import check, server


OWNER = "sqlite-stage6@example.test"
PASSWORD = "sqlite-test-fixture-password"
HOST = "127.0.0.1"
HUB = f"http://{HOST}:8000"
FILES = f"http://{HOST}:8082"
NOTIFICATION = f"http://{HOST}:8083"
JWT_KEY = FIXTURE_JWT_KEY.decode("ascii")
MIB = 1 << 20


def request(url, *, token=None, body=None, headers=None, expected=200, method=None):
    headers = {"Accept": "application/json", **(headers or {})}
    if token:
        headers["Authorization"] = "Token " + token
    try:
        response = urlopen(Request(url, data=body, headers=headers, method=method), timeout=15)
    except HTTPError as error:
        if error.code != expected:
            public_path = urlsplit(url).path
            if public_path.startswith(("/files/", "/upload-api/")):
                public_path = "/" + public_path.split("/")[1]
            detail = ""
            with error:
                if error.code == 404 and public_path.startswith("/api2/repos/") and public_path.endswith("/file/"):
                    # Preserve Seahub's distinction without logging signed links or other response bodies.
                    try:
                        body = error.read(256)
                    except OSError:
                        body = b""
                    for message in ("Library not found.", "File not found"):
                        if message.encode() in body:
                            detail = f"（{message}）"
                            break
            raise ValueError(f"{public_path} 返回 HTTP {error.code}{detail}") from error
        response = error
    with response:
        check("HTTP 状态", expected, response.status)
        data = response.read()
        if response.headers.get_content_type() == "application/json":
            return json.loads(data)
        return data


def login(device=None):
    fields = {"username": OWNER, "password": PASSWORD}
    if device:
        fields.update({"platform": "linux", "device_id": device.peer_id, "device_name": device.label,
                       "client_version": "9.0.22", "platform_version": ""})
    return request(HUB + "/api2/auth-token/", body=urlencode(fields).encode(),
                   headers={"Content-Type": "application/x-www-form-urlencoded"})["token"]


def download_info(repo, auth):
    info = request(f"{HUB}/api2/repos/{repo}/download-info/", token=auth)
    check("真实 Seahub 库权限", "rw", info["permission"])
    return info


def upload(repo, auth, name, payload):
    link = request(f"{HUB}/api2/repos/{repo}/upload-link/?p=%2F", token=auth)
    boundary = "seafile-stage6-handoff"
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="parent_dir"\r\n\r\n/\r\n'
            f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
            'Content-Type: application/octet-stream\r\n\r\n').encode()
    body += payload + f"\r\n--{boundary}--\r\n".encode()
    started = time.perf_counter()
    result = request(link + "?ret-json=1", body=body, headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    check("真实 Web 上传返回文件", [name, len(payload)], [result[0]["name"], result[0]["size"]])
    return time.perf_counter() - started


def web_download(repo, auth, name, payload):
    path = urlencode({"p": f"/{name}"})
    link = request(f"{HUB}/api2/repos/{repo}/file/?{path}", token=auth)
    started = time.perf_counter()
    actual = request(link)
    elapsed = time.perf_counter() - started
    check(f"Web 内容 {name}", sha256(payload).hexdigest(), sha256(actual).hexdigest())
    return elapsed


@contextmanager
def child(command, logfile, env=None, cwd=None):
    with logfile.open("w") as output, subprocess.Popen(
        [str(arg) for arg in command], env=env, cwd=cwd, stdout=output, stderr=subprocess.STDOUT,
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def ready(url, expected, process):
    def available():
        try:
            return request(url) == expected
        except URLError:
            return False
    await_condition(available, process)


@contextmanager
def resources(inputs, root, workspace):
    env = {**os.environ, "JWT_PRIVATE_KEY": JWT_KEY, "SEAFILE_LOG_TO_STDOUT": "true",
           "NOTIFICATION_SERVER_HOST": HOST, "NOTIFICATION_SERVER_PORT": "8083",
           "NOTIFICATION_SERVER_SQLITE_GROUP_DB": str(root / "ccnet/GroupMgr/groupmgr.db")}
    redis_command = ["redis-server", "--bind", HOST, "--save", "", "--appendonly", "no"]
    with child(redis_command, workspace / "redis.log") as redis, child(
        [inputs.notification, "-c", root, "-l", "-"], workspace / "notification.log", env,
    ) as notification:
        await_condition(lambda: subprocess.run(["redis-cli", "-h", HOST, "ping"], capture_output=True).stdout == b"PONG\n", redis)
        # The notification ping response uses its HTTP default content type.
        await_condition(lambda: ping_notification(), notification)
        yield notification


def ping_notification():
    try:
        value = request(NOTIFICATION + "/ping")
        return (json.loads(value) if isinstance(value, bytes) else value) == {"ret": "pong"}
    except URLError:
        return False


@contextmanager
def stack(inputs, root, workspace, label, *, go):
    configure(root, 8082, go=go, overrides={})
    env = {"ENABLE_GO_FILESERVER": str(go).lower(), "ENABLE_NOTIFICATION_SERVER": "true", "SITE_ROOT": "/",
           "INNER_NOTIFICATION_SERVER_URL": NOTIFICATION, "JWT_PRIVATE_KEY": JWT_KEY}
    pidfile = workspace / f"{label}.pid"
    args = ("--enable-management-rpcs", "--enable-share-writes") if go else ("-P", str(pidfile))
    core = inputs.go_core if go else inputs.baseline
    with server(core, root, env_overrides=env, extra_args=args) as (rpc, endpoint), ExitStack() as children:
        if go:
            process = children.enter_context(running_fileserver(inputs.go_fileserver, root, endpoint.parent, 8082,
                                             {**os.environ, **env}))
            http_pid = process.pid
        else:
            await_http(8082)
            http_pid = int(pidfile.read_text())
        with seahub_server(inputs, root, workspace, label, endpoint.parent, env):
            yield rpc, http_pid


@contextmanager
def seahub_server(inputs, root, workspace, label, rpc_dir, env):
    hub_env = {**os.environ, **env, "REDIS_HOST": HOST, "SEAFILE_CENTRAL_CONF_DIR": str(root),
               "SEAFILE_DATA_DIR": str(root / "data"), "SEAFILE_RPC_PIPE_PATH": str(rpc_dir),
               "CCNET_CONF_DIR": str(root / "ccnet"), "SEAHUB_LOG_DIR": str(workspace)}
    python_roots = (str(inputs.seahub), str(inputs.seahub / "thirdpart"), os.environ.get("PYTHONPATH", ""))
    hub_env["PYTHONPATH"] = os.pathsep.join(part for part in python_roots if part)
    logfile = workspace / f"{label}-seahub.log"
    manage = [inputs.seahub_python, inputs.seahub / "manage.py"]
    if not (workspace / "seahub.db").exists():
        migration_log = workspace / "migration.log"
        with migration_log.open("w") as output:
            migration = subprocess.run([*manage, "migrate", "--run-syncdb", "--noinput"],
                                       cwd=inputs.seahub, env=hub_env, stdout=output, stderr=subprocess.STDOUT)
        if migration.returncode:
            raise ValueError(f"Seahub SQLite 初始化失败\n{migration_log.read_text()[-3500:]}")
    command = [*manage, "runserver", "--noreload", f"{HOST}:8000"]
    with child(command, logfile, hub_env, inputs.seahub) as hub:
        try:
            ready(HUB + "/api2/ping/", "pong", hub)
            yield
        except (OSError, ValueError):
            for line in logfile.read_text()[-4000:].splitlines():
                if " HTTP/" not in line:
                    print(line, file=sys.stderr)
            raise


def rss_mib(pid):
    status = Path(f"/proc/{pid}/status").read_text()
    for line in status.splitlines():
        if line.startswith("VmRSS:"):
            return round(int(line.split()[1]) / 1024, 1)
    raise ValueError(f"/proc/{pid}/status 缺少 VmRSS")


def web_measure(root, repo, auth, name, payload, http_pid, observations, label):
    up = upload(repo, auth, name, payload)
    down = web_download(repo, auth, name, payload)
    observations[label] = {"upload_MiB_s": round(len(payload) / MIB / up, 2),
                           "download_MiB_s": round(len(payload) / MIB / down, 2),
                           "download_ms": round(down * 1000, 1), "http_process_RSS_MiB": rss_mib(http_pid)}
    check("Web 写入后有主分支", True, bool(head(root, repo)))


class Device:
    def __init__(self, workspace, label):
        self.label = label
        self.root = workspace / label
        self.worktree = self.root / "checkout/library"
        self.peer_id = None
        self.auth = None
        self.sync_token = None

    def refresh(self, repo):
        self.auth = login(self)
        info = download_info(repo, self.auth)
        self.sync_token = info["token"]
        return info

    def clone(self, desktop, repo):
        self.peer_id = expect(desktop, "seafile_get_config", "client_id")
        info = self.refresh(repo)
        self.worktree.mkdir()
        result = expect(desktop, "seafile_clone", repo, info["repo_version"], info["repo_name"],
                        str(self.worktree), self.sync_token, None, None, info["email"], None, 0,
                        json.dumps({"server_url": HUB, "is_readonly": 0}))
        check(f"{self.label} 克隆任务", repo, result)

    def tree(self):
        return {path.name: path.read_bytes() for path in self.worktree.iterdir() if path.is_file()}

    def notification_connected(self):
        logfile = self.root / "config/logs/seafile.log"
        return "Successfully connected to notification server" in logfile.read_text()


def converge(devices, expected):
    def matches():
        try:
            return all(device.tree() == expected for device in devices)
        except FileNotFoundError:
            # A downloader can rename its temporary file during enumeration.
            return False

    await_condition(matches)


@contextmanager
def desktops(inputs, devices):
    with ExitStack() as processes:
        yield [processes.enter_context(running_client(inputs.client, device.root))[0] for device in devices]


def verify_stats(root, repo, expected):
    size, count = sum(map(len, expected.values())), len(expected)
    def matches():
        with closing(sqlite3.connect(root / "data/seafile.db")) as db:
            actual = db.execute("SELECT s.size, c.file_count, s.head_id, b.commit_id FROM RepoSize s "
                                "JOIN RepoFileCount c USING(repo_id) JOIN Branch b USING(repo_id) "
                                "WHERE s.repo_id=? AND b.name='master'", (repo,)).fetchone()
        return actual is not None and actual[:2] == (size, count) and actual[2] == actual[3]
    await_condition(matches)


def device_registration(root, token):
    with closing(sqlite3.connect(root / "data/seafile.db")) as db:
        result = db.execute("SELECT peer_id FROM RepoTokenPeerInfo WHERE token=?", (token,)).fetchone()
    return result[0] if result else None


def client_writes(inputs, devices, root, repo, expected, observations):
    left, right = devices
    started = time.perf_counter()
    with desktops(inputs, devices) as clients:
        for device, desktop in zip(devices, clients, strict=True):
            device.clone(desktop, repo)
        converge(devices, expected)
        for device in devices:
            await_condition(lambda: device_registration(root, device.sync_token) == device.peer_id)
        observations["two_clones_s"] = round(time.perf_counter() - started, 2)
        await_condition(lambda: all(device.notification_connected() for device in devices))
        print("两个锁定客户端用真实 Seahub 下发的独立令牌完成克隆及 WebSocket 连接", flush=True)
        for device, name, payload in ((left, "from-left.txt", b"left client edit\n"),
                                      (right, "from-right.txt", b"right client edit\n")):
            started = time.perf_counter()
            (device.worktree / name).write_bytes(payload)
            expected[name] = payload
            converge(devices, expected)
            observations[f"{device.label}_incremental_s"] = round(time.perf_counter() - started, 2)
        print("两个客户端双向增量通过", flush=True)

    collision = "shared.report.txt"
    samples = [b"offline edit on the left\n", b"offline edit on the right\n"]
    for device, content in zip(devices, samples, strict=True):
        (device.worktree / collision).write_bytes(content)
    with desktops(inputs, devices):
        def resolved():
            result = left.tree()
            conflict = [path for path in result if "SFConflict" in path]
            if len(conflict) != 1 or result != right.tree() or collision not in result:
                return False
            return sorted([result[collision], result[conflict[0]]]) == sorted(samples)
        await_condition(resolved)
        expected.update(left.tree())
        print("同名离线更改收敛，两个原始版本均保留", flush=True)

    started = time.perf_counter()
    before = head(root, repo)
    with desktops(inputs, (right,)):
        name, payload = "while-left-offline.txt", b"right writes during the left disconnect\n"
        (right.worktree / name).write_bytes(payload)
        expected[name] = payload
        await_condition(lambda: head(root, repo) != before)
        with desktops(inputs, (left,)):
            converge(devices, expected)
    observations["reconnect_s"] = round(time.perf_counter() - started, 2)
    print("断线客户端重新连回后完成增量", flush=True)


def revoke_and_recover(inputs, devices, root, repo, expected):
    left, right = devices
    old = left.sync_token
    headers = {"Seafile-Repo-Token": old}
    url = f"{FILES}/repo/{repo}/commit/HEAD"
    request(url, headers=headers)
    check("真实 Seahub 撤销设备", {}, request(HUB + "/api2/logout-device/", token=left.auth, body=b""))
    request(url, headers=headers, expected=403)
    check("撤销设备的旧同步令牌行", None, device_registration(root, old))
    request(url, headers={"Seafile-Repo-Token": right.sync_token})

    name, payload = "after-renewal.txt", b"client write with a replacement Seahub token\n"
    (left.worktree / name).write_bytes(payload)
    expected[name] = payload
    with desktops(inputs, devices) as clients:
        left.refresh(repo)
        check("Seahub 签发新的同步令牌", True, left.sync_token != old)
        check("客户端更新本地同步令牌", 0, expect(clients[0], "seafile_set_repo_token", repo, left.sync_token))
        converge(devices, expected)
    print("撤销一个真实设备后旧令牌返回 403，新令牌恢复同步", flush=True)
    return old


def recover_file(inputs, devices, root, repo, expected):
    auth = login()
    base = head(root, repo)
    history = request(f"{HUB}/api2/repos/{repo}/history/", token=auth)
    check("Seahub 历史包含当前提交", True, any(item["id"] == base for item in history["commits"]))
    name = "after-renewal.txt"
    path = "/" + name
    with desktops(inputs, devices):
        (devices[0].worktree / name).unlink()
        converge(devices, {key: value for key, value in expected.items() if key != name})
        response = request(f"{HUB}/api/v2.1/repos/{repo}/trash/revert-dirents/", token=auth,
                           body=urlencode({"path": path, "commit_id": base}).encode(),
                           headers={"Content-Type": "application/x-www-form-urlencoded"})
        check("Seahub 从历史恢复文件", {"success": [{"path": path, "is_dir": False}], "failed": []}, response)
        converge(devices, expected)
    web_download(repo, auth, name, expected[name])
    print("Seahub 历史恢复的文件已同步到两个客户端", flush=True)


def restore_library(inputs, devices, root, repo, expected, committed):
    auth = login()
    address = f"{HUB}/api2/repos/{repo}/"
    request(address, token=auth, expected=404)
    result = request(f"{HUB}/api/v2.1/deleted-repos/", token=auth,
                     body=urlencode({"repo_id": repo}).encode(),
                     headers={"Content-Type": "application/x-www-form-urlencoded"})
    check("Seahub 从整库回收站恢复", {"success": True}, result)
    check("Go 重启后恢复原始 head", committed, head(root, repo))
    name, payload = "after-restore.txt", b"desktop update after restoring the library\n"
    with desktops(inputs, devices):
        converge(devices, expected)
        (devices[0].worktree / name).write_bytes(payload)
        expected[name] = payload
        converge(devices, expected)
    web_download(repo, auth, name, payload)
    print("Go 重启后通过 Seahub 恢复库，两个客户端继续增量同步", flush=True)


def maintain_offline(inputs, root, repo):
    data = root / "data"
    dangling = b"synthetic v8 orphan block for offline collection"
    oid = sha1(dangling).hexdigest()
    path = data / "storage/blocks" / repo / oid[:2] / oid[2:]
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as output:
        output.write(dangling)
    flags = ["-F", str(root), "-c", str(root / "ccnet"), "-d", str(data)]
    for binary, options in ((inputs.v8_fsck, []), (inputs.v8_gc, ["-D", "-R", "-V"]), (inputs.v8_gc, ["-R"])):
        result = subprocess.run([binary, *flags, *options, repo], stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, timeout=45)
        if result.returncode or any(term in result.stdout for term in (" is damaged", " is missing", " is corrupted")):
            raise ValueError(f"{binary.name} 离线维护失败\n{result.stdout[-3500:]}")
        if "-D" in options:
            check("Go dry-run 保留候选块", sha256(dangling).hexdigest(), sha256(path.read_bytes()).hexdigest())
    check("Go 离线回收删除孤立块", False, path.exists())
    print("停服后通过 Go fsck、GC dry-run 和 FS/块回收", flush=True)


def run(inputs):
    observations = {}
    with TemporaryDirectory(prefix="sf-seahub-", dir="/tmp") as directory:
        workspace = Path(directory)
        root = workspace / "server"
        v2 = inputs.fixtures.parent / "v2"
        snapshot, _ = load_scenarios(v2, "permissions")
        prepare(v2, snapshot, root)
        hub_db = workspace / "seahub.db"
        if inputs.seahub_db:
            with closing(sqlite3.connect(inputs.seahub_db.as_uri() + "?mode=ro", uri=True)) as seed, closing(
                sqlite3.connect(hub_db),
            ) as db:
                seed.backup(db)
        (root / "seahub_settings.py").write_text(
            f'DATABASES = {{"default": {{"ENGINE": "django.db.backends.sqlite3", "NAME": {str(hub_db)!r}}}}}\n'
            f'ALLOWED_HOSTS = ["{HOST}", "localhost"]\nFILE_SERVER_ROOT = {FILES!r}\n'
            f'ENABLE_NOTIFICATION_SERVER = True\nNOTIFICATION_SERVER_URL = {NOTIFICATION!r}\n', encoding="utf-8",
        )
        devices = (Device(workspace, "left"), Device(workspace, "right"))
        # Deterministic binary data spans multiple protocol blocks without writing a fixture archive.
        sample = bytes(range(256)) * (12 * MIB // 256)
        expected = {"c-source.bin": sample}
        with resources(inputs, root, workspace):
            with stack(inputs, root, workspace, "c-initial", go=False) as (rpc, pid):
                check("创建合成账号", 0, expect(rpc, "add_emailuser", OWNER, PASSWORD, 0, 1))
                repo = expect(rpc, "seafile_create_repo", "SQLite stage 6 transfer", "fixture", OWNER, None, 2, None, None)
                web_measure(root, repo, login(), "c-source.bin", sample, pid, observations, "C_initial")
                before = head(root, repo)
                print("真实 Seahub 经 C HTTP 上传成功", flush=True)
            with stack(inputs, root, workspace, "go", go=True) as (_, pid):
                check("Go 打开原 SQLite head", before, head(root, repo))
                auth = login()
                web_download(repo, auth, "c-source.bin", sample)
                expected["go-source.bin"] = sample[::-1]
                web_measure(root, repo, auth, "go-source.bin", expected["go-source.bin"], pid, observations, "Go")
                client_writes(inputs, devices, root, repo, expected, observations)
                revoked_token = revoke_and_recover(inputs, devices, root, repo, expected)
                if inputs.v8_gc:
                    recover_file(inputs, devices, root, repo, expected)
                verify_stats(root, repo, expected)
                committed = head(root, repo)
                if inputs.v8_gc:
                    check("Seahub 删除整库", "success", request(
                        f"{HUB}/api2/repos/{repo}/", token=login(), method="DELETE"))
            with stack(inputs, root, workspace, "go-restart", go=True) as (rpc, _):
                if inputs.v8_gc:
                    restore_library(inputs, devices, root, repo, expected, committed)
                    check("设置维护保留只保留 head", 0, expect(rpc, "set_repo_history_limit", repo, 0))
                    committed = head(root, repo)
                check("Go 重启保持主分支", committed, head(root, repo))
                web_download(repo, login(), "after-renewal.txt", expected["after-renewal.txt"])
                verify_stats(root, repo, expected)
            if inputs.v8_gc:
                maintain_offline(inputs, root, repo)
            with stack(inputs, root, workspace, "c-takeover", go=False) as (_, pid):
                check("C 接管后保持 Go head", committed, head(root, repo))
                request(f"{FILES}/repo/{repo}/commit/HEAD", headers={"Seafile-Repo-Token": revoked_token}, expected=403)
                auth = login()
                if inputs.v8_gc:
                    history = request(f"{HUB}/api2/repos/{repo}/history/", token=auth)
                    check("C 接管后的历史保留边界", [committed], [item["id"] for item in history["commits"]])
                for name, payload in expected.items():
                    web_download(repo, auth, name, payload)
                with desktops(inputs, devices):
                    expected["c-takeover.bin"] = b"returned to the pinned C fileserver\n" + sample
                    web_measure(root, repo, auth, "c-takeover.bin", expected["c-takeover.bin"], pid, observations, "C_takeover")
                    converge(devices, expected)
                    name, payload = "client-after-takeover.txt", b"actual client write after C resumed\n"
                    (devices[0].worktree / name).write_bytes(payload)
                    expected[name] = payload
                    converge(devices, expected)
                    web_download(repo, auth, name, payload)
                    verify_stats(root, repo, expected)
                print("同数据回退至 C 后，真实 Web 与两个客户端均继续读写", flush=True)
        print(json.dumps(observations, ensure_ascii=False, indent=2), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixtures", "baseline", "go-core", "go-fileserver", "client", "notification", "seahub", "seahub-python"):
        parser.add_argument("--" + name, type=lambda value: Path(value).resolve(strict=True), required=True)
    parser.add_argument("--seahub-db", type=lambda value: Path(value).resolve(strict=True))
    parser.add_argument("--v8-fsck", type=lambda value: Path(value).resolve(strict=True))
    parser.add_argument("--v8-gc", type=lambda value: Path(value).resolve(strict=True))
    inputs = parser.parse_args()
    if bool(inputs.v8_fsck) != bool(inputs.v8_gc):
        parser.error("v8 回放需要同时指定 fsck 和 GC")
    try:
        run(inputs)
    except (KeyError, ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
        parser.exit(1, f"SQLite 实际迁移回放失败：{error}\n")


if __name__ == "__main__":
    main()
