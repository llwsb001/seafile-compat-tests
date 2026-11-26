#!/usr/bin/env python3
# /// script
# dependencies = ["websocket-client==1.8.0"]
# ///
"""Replay authenticated DAV and notifications from a Linux SQLite release tree."""

import argparse
from base64 import b64encode
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from hashlib import sha256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import quote

import websocket

from check_fileserver_notification import http, publisher_probe, subscribe
from check_fileserver_seahub import (
    Device, FILES, HOST, JWT_KEY, NOTIFICATION, OWNER, PASSWORD,
    child, converge, desktops, verify_stats,
)
from check_fileserver_sync_client import await_condition, expect
from compare_fileserver import configure, reserve_port
from compare_permissions import load_scenarios, prepare
from compare_read_rpc import CompatClient
from compare_share_writes import check


FILES_PORT = 8082
NOTIFICATION_PORT = 8083
VIEWER = "dav-viewer@example.test"
REPO_NAME = "SQLite release DAV"
FILE = "报表.txt"


def dav_request(port, method, path="", *, user=OWNER, payload=None):
    authorization = b64encode(f"{user}:{PASSWORD}".encode()).decode("ascii")
    headers = {"Authorization": "Basic " + authorization}
    if method == "PROPFIND":
        headers["Depth"] = "1"
    if payload is not None:
        headers["Content-Type"] = "application/octet-stream"
    with closing(HTTPConnection(HOST, port, timeout=5)) as connection:
        connection.request(method, f"/seafdav/{path}", body=payload, headers=headers)
        with connection.getresponse() as response:
            return response.status, response.read()


def verify_bytes(label, response, expected):
    status, body = response
    check(f"{label} HTTP 状态", 200, status)
    check(f"{label} SHA-256", sha256(expected).hexdigest(), sha256(body).hexdigest())


def head(root, repo):
    with closing(sqlite3.connect(root / "seafile-data/seafile.db")) as db:
        return db.execute("SELECT commit_id FROM Branch WHERE repo_id=? AND name='master'", (repo,)).fetchone()[0]


def file_jobs_drained(root, repo):
    with closing(sqlite3.connect(root / "seafile-data/seafile.db")) as db:
        return not db.execute("SELECT 1 FROM GoFileWriteQueue WHERE repo_id=?", (repo,)).fetchone()


def service_pid(root, name):
    try:
        return int((root / f"pids/{name}.pid").read_text())
    except FileNotFoundError:
        return None


def client_connections(device):
    log = device.root / "config/logs/seafile.log"
    try:
        return log.read_text().count("Successfully connected to notification server")
    except FileNotFoundError:
        return 0


@dataclass(frozen=True)
class Release:
    launcher: Path
    version: Path
    implementation: str

    @contextmanager
    def running(self, env):
        conf = self.version.parent / "conf"
        configure(conf, FILES_PORT, go=self.implementation == "go", overrides={})
        prefix = [self.launcher, "--version-dir", self.version, "--implementation", self.implementation]
        subprocess.run([*prefix, "start"], env=env, check=True, timeout=50)
        try:
            process = "seafile-controller" if self.implementation == "go" else "seaf-server"
            pid = service_pid(self.version.parent, process)
            check("发行入口使用的可执行文件", str((self.version / "seafile/bin" / process).resolve()),
                  str(Path(f"/proc/{pid}/exe").resolve(strict=True)))
            yield CompatClient(str(self.version / "runtime/seafile.sock"))
        finally:
            subprocess.run([*prefix, "stop"], env=env, check=True, timeout=50)


def prepare_installation(args, root, dav_port):
    scenario, _ = load_scenarios(args.fixtures, "permissions")
    prepare(args.fixtures, scenario, root)
    (root / "data").rename(root / "seafile-data")
    conf = root / "conf"
    conf.mkdir()
    (root / "seafile.conf").rename(conf / "seafile.conf")
    (conf / "seafdav.conf").write_text(f"[WEBDAV]\nenabled=true\nhost={HOST}\nport={dav_port}\nshow_repo_id=true\n")
    (conf / "seahub_settings.py").write_text(
        f'DATABASES = {{"default": {{"ENGINE": "django.db.backends.sqlite3", "NAME": {str(root / "seahub.db")!r}}}}}\n'
        f'ALLOWED_HOSTS = [{HOST!r}, "localhost"]\nFILE_SERVER_ROOT = {FILES!r}\n'
        f'ENABLE_NOTIFICATION_SERVER = True\nNOTIFICATION_SERVER_URL = {NOTIFICATION!r}\n',
        encoding="utf-8",
    )
    if args.seahub_db:
        with closing(sqlite3.connect(args.seahub_db.as_uri() + "?mode=ro", uri=True)) as seed, closing(
            sqlite3.connect(root / "seahub.db"),
        ) as db:
            seed.backup(db)

    go_release = root / "go-release"
    shutil.copytree(args.go_release, go_release)
    (go_release / "seahub").symlink_to(args.seahub, target_is_directory=True)
    c_release = root / "c-release"
    (c_release / "seafile/bin").mkdir(parents=True)
    shutil.copy2(args.c_core, c_release / "seafile/bin/seaf-server")
    launcher = args.launcher or go_release / "seafile/bin/seafile-sqlite"
    return Release(launcher, go_release, "go"), Release(launcher, c_release, "c")


@contextmanager
def running_notification(release, root, label):
    binary = release.version / "seafile/bin/notification-server"
    env = {**os.environ, "JWT_PRIVATE_KEY": JWT_KEY, "SEAFILE_LOG_TO_STDOUT": "true",
           "NOTIFICATION_SERVER_HOST": HOST, "NOTIFICATION_SERVER_PORT": str(NOTIFICATION_PORT),
           "NOTIFICATION_SERVER_SQLITE_GROUP_DB": str(root / "ccnet/GroupMgr/groupmgr.db")}
    with child([binary, "-c", root / "conf", "-l", "-"], root / f"notification-{label}.log", env) as process:
        def ready():
            try:
                status, response = http(NOTIFICATION_PORT, "GET", "/ping")
            except ConnectionRefusedError:
                return False
            return status == 200 and json.loads(response) == {"ret": "pong"}

        await_condition(ready, process)
        check("通知进程使用发行归档", str(binary.resolve()), str(Path(f"/proc/{process.pid}/exe").resolve(strict=True)))
        yield process.pid


def checked_dav_listing(port):
    try:
        status, body = dav_request(port, "PROPFIND")
    except ConnectionRefusedError:
        return False
    if status != 207:
        raise ValueError(f"认证后的 DAV 列表返回 HTTP {status}")
    if quote(REPO_NAME).encode() not in body:
        raise ValueError("DAV 列表缺少本次安装创建的库")
    return True


def run(args):
    dav_port = reserve_port({8000, FILES_PORT, NOTIFICATION_PORT})
    with TemporaryDirectory(prefix="sf-rel-services-", dir="/tmp") as directory:
        workspace = Path(directory)
        root = workspace / "instance"
        go, baseline = prepare_installation(args, root, dav_port)
        with publisher_probe(NOTIFICATION_PORT) as proxy, child(
            ["redis-server", "--bind", HOST, "--save", "", "--appendonly", "no"], workspace / "redis.log",
        ):
            env = {**os.environ, "JWT_PRIVATE_KEY": JWT_KEY, "ENABLE_NOTIFICATION_SERVER": "true",
                   "INNER_NOTIFICATION_SERVER_URL": f"http://{HOST}:{proxy.server_port}",
                   "SEAFDAV_WORKERS": "1", "SEAFILE_LOG_TO_STDOUT": "true",
                   "PATH": os.pathsep.join((str(args.dav_python.parent), os.environ.get("PATH", os.defpath))),
                   "PYTHONPATH": args.dav_pythonpath}
            with go.running(env) as rpc:
                for user in (OWNER, VIEWER):
                    check("创建合成账号", 0, expect(rpc, "add_emailuser", user, PASSWORD, 0, 1))
                repo = expect(rpc, "seafile_create_repo", REPO_NAME, "release fixture", OWNER, None, 2, None, None)
                with closing(sqlite3.connect(root / "seafile-data/seafile.db")) as db:
                    db.execute("INSERT INTO SharedRepo (repo_id, from_email, to_email, permission) VALUES (?, ?, ?, 'r')",
                               (repo, OWNER, VIEWER))
                    db.commit()
                await_condition(lambda: checked_dav_listing(dav_port))
                resource = f"{quote(REPO_NAME)}-{repo[:6]}/{quote(FILE)}"
                first, second = b"first released DAV content\n", b"updated after both service restarts\n"
                hub_env = {**env, "PYTHONPATH": args.seahub_pythonpath, "REDIS_HOST": HOST,
                           "SEAFILE_CENTRAL_CONF_DIR": str(root / "conf"), "SEAFILE_DATA_DIR": str(root / "seafile-data"),
                           "SEAFILE_RPC_PIPE_PATH": str(go.version / "runtime"), "CCNET_CONF_DIR": str(root / "ccnet"),
                           "SEAHUB_LOG_DIR": str(root / "logs")}
                manage = [args.seahub_python, args.seahub / "manage.py"]
                if not (root / "seahub.db").exists():
                    subprocess.run([*manage, "migrate", "--run-syncdb", "--noinput"], cwd=args.seahub,
                                   env=hub_env, check=True, timeout=120)
                devices = (Device(workspace, "left"), Device(workspace, "right"))
                with child([*manage, "runserver", "--noreload", f"{HOST}:8000"],
                           workspace / "seahub.log", hub_env, args.seahub) as hub:
                    def hub_ready():
                        try:
                            return http(8000, "GET", "/api2/ping/")[0] == 200
                        except ConnectionRefusedError:
                            return False
                    await_condition(hub_ready, hub)
                    token = expect(rpc, "seafile_generate_repo_token", repo, OWNER)
                    for phase, payload, expected_status in (("initial", first, 201), ("restart", second, 204)):
                        connections = [client_connections(device) for device in devices]
                        with running_notification(go, root, phase) as notifier, desktops(args, devices) as clients, ExitStack() as stack:
                            if phase == "initial":
                                original_notifier = notifier
                                for device, client in zip(devices, clients, strict=True):
                                    device.clone(client, repo)
                                converge(devices, {})
                            else:
                                if notifier == original_notifier:
                                    raise ValueError("通知服务重启后仍沿用旧进程")
                            await_condition(lambda: all(
                                client_connections(device) > previous
                                for device, previous in zip(devices, connections, strict=True)
                            ))
                            streams = [stack.enter_context(closing(websocket.create_connection(
                                f"ws://{HOST}:{NOTIFICATION_PORT}/", timeout=8,
                            ))) for _ in devices]
                            for stream in streams:
                                subscribe(stream, FILES_PORT, {repo: token})
                            before = head(root, repo)
                            status, _ = dav_request(dav_port, "PUT", resource, payload=payload)
                            check("DAV 文件内容发布", expected_status, status)
                            current = head(root, repo)
                            if current == before:
                                raise ValueError("DAV 写入未更新 SQLite head")
                            event = {"type": "repo-update", "content": {"repo_id": repo, "commit_id": current}}
                            check("外部 /events 核验", [], proxy.errors)
                            check("通知服务接受已发布 head", [[200, event]], [list(item) for item in proxy.received])
                            proxy.received.clear()
                            for stream in streams:
                                check("WebSocket 收到发行通知", event, json.loads(stream.recv()))
                            converge(devices, {FILE: payload})
                            verify_bytes("写入者读取 Unicode 文件内容", dav_request(dav_port, "GET", resource), payload)
                            verify_bytes("只读账号可读取相同内容", dav_request(dav_port, "GET", resource, user=VIEWER), payload)
                            status, _ = dav_request(dav_port, "PUT", resource, user=VIEWER, payload=b"denied")
                            check("只读账号 PUT", 403, status)
                            check("拒绝后 SQLite head 保持不变", current, head(root, repo))
                            print(f"{phase}：通知进程 PID {notifier}，两个 WebSocket 和两个真实客户端下载到同一提交",
                                  flush=True)
                        if phase == "initial":
                            old_pid = service_pid(root, "seafdav")
                            old_core = service_pid(root, "seaf-server")
                            old_http = service_pid(root, "fileserver")
                            os.kill(old_pid, signal.SIGKILL)
                            await_condition(lambda: service_pid(root, "seafdav") not in (None, old_pid) and checked_dav_listing(dav_port))
                            check("DAV 重启后核心 PID", old_core, service_pid(root, "seaf-server"))
                            check("DAV 重启后 HTTP PID", old_http, service_pid(root, "fileserver"))
                await_condition(lambda: file_jobs_drained(root, repo))
                # The existing stats validator takes a root whose database is at data/seafile.db.
                stats_view = workspace / "stats"
                stats_view.mkdir()
                (stats_view / "data").symlink_to(root / "seafile-data")
                verify_stats(stats_view, repo, {FILE: second})
                print("Go 发行树通过 DAV 创建与覆盖、只读拒绝、DAV 和通知重启以及双客户端增量")
            with baseline.running(env) as rpc:
                oid = expect(rpc, "seafile_get_file_id_by_path", repo, f"/{FILE}")
                token = expect(rpc, "seafile_web_get_access_token", repo, oid, "download", OWNER, 0)
                verify_bytes("原 C 发行入口读取 Go 的 DAV 文件",
                             http(FILES_PORT, "GET", f"/files/{token}/{quote(FILE)}"), second)
                check("C 接管后继续写入", 0,
                      expect(rpc, "seafile_post_empty_file", repo, "/", "after-c.txt", OWNER))
            print("原 C 发行入口完成同一数据接管、字节核对和新写入")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixtures", "go-release", "c-core", "seahub", "seahub-python", "dav-python", "client"):
        parser.add_argument("--" + name, required=True, type=lambda value: Path(value).absolute())
    parser.add_argument("--launcher", type=lambda value: Path(value).absolute(),
                        help="launcher from the staged service change, defaults to the installed command")
    parser.add_argument("--seahub-db", type=lambda value: Path(value).absolute())
    for name in ("seahub-pythonpath", "dav-pythonpath"):
        parser.add_argument("--" + name, default=os.environ.get("PYTHONPATH", ""))
    args = parser.parse_args()
    try:
        run(args)
    except (KeyError, OSError, RuntimeError, sqlite3.Error, subprocess.SubprocessError, ValueError) as error:
        parser.exit(1, f"SQLite 发行服务验收失败：{error}\n")


if __name__ == "__main__":
    main()
