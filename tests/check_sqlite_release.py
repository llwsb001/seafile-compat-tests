#!/usr/bin/env python3
"""Exercise an installed Linux SQLite archive and retained C release on one dataset."""

import argparse
from base64 import b64encode
from contextlib import closing, contextmanager, nullcontext
from dataclasses import dataclass
from hashlib import sha1, sha256 as digest
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import platform
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import tarfile
from tempfile import TemporaryDirectory
from urllib.parse import quote

from check_fileserver_seahub import (
    Device, FILES, HOST, HUB, JWT_KEY, NOTIFICATION, OWNER, PASSWORD, child, client_writes, converge,
    desktops, login, ready, request, resources, restore_library, upload, verify_stats, web_download,
)
from check_fileserver_sync_client import await_condition, expect, head
from compare_fileserver import configure, reserve_port, virtual_projections
from compare_permissions import DATABASES, call_raw, read_json, sha256
from compare_read_rpc import CompatClient
from compare_share_writes import check, substitute
from compare_stage4 import inspect_file, restore_archive, seed_databases
from sqlite_v8 import C_COMMIT, load_fixtures, prepare_copy


BINARIES = ("seaf-server-go", "fileserver", "seafile-controller", "notification-server",
            "seaf-fsck", "seafserv-gc", "seafile-sqlite", "seafile-sqlite-snapshot")
BASELINE_BINARIES = ("seaf-server", "seaf-fsck", "seafserv-gc")
REPO_NAME = "SQLite installed release"
DAV_FILE = "版本交接.txt"


def command(arguments, *, env=None, expected=0, contains=None, cwd=None):
    result = subprocess.run(arguments, cwd=cwd, env=env, timeout=130, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    if result.returncode != expected or (contains and contains not in result.stdout):
        raise ValueError(f"{Path(arguments[0]).name} 退出码 {result.returncode}，预期 {expected}\n"
                         + result.stdout[-4000:])
    return result.stdout


def install_archive(archive, expected, version):
    if not re.fullmatch(r"[0-9a-f]{64}", expected):
        raise ValueError("需要外部提供的发行归档完整 SHA-256")
    check("发行归档 SHA-256", expected, sha256(archive))
    version.mkdir()
    with tarfile.open(archive, "r:gz") as bundle:
        members = bundle.getmembers()
        if not members or any(not (item.isfile() or item.isdir()) for item in members):
            raise ValueError("发行包需要普通文件和目录")
        bundle.extractall(version, members=members, filter="data")
    digests = {}
    for line in (version / "SHA256SUMS").read_text(encoding="utf-8").splitlines():
        match = re.fullmatch(r"([0-9a-f]{64})  ([A-Za-z0-9_./-]+)", line)
        if not match:
            raise ValueError("发行 SHA256SUMS 内容无效")
        sha, name = match.groups()
        if name in digests:
            raise ValueError(f"发行 SHA256SUMS 重复记录 {name}")
        digests[name] = sha
    files = {path.relative_to(version).as_posix() for path in version.rglob("*") if path.is_file()}
    check("发行归档清单完整", sorted(files - {"SHA256SUMS"}), sorted(digests))
    for name, expected_sha in digests.items():
        check(f"安装文件 {name} SHA-256", expected_sha, sha256(version / name))
    for name in ("init.py", *(f"seafile/bin/{binary}" for binary in BINARIES)):
        if name not in digests or not os.access(version / name, os.X_OK):
            raise ValueError(f"发行归档缺少可执行文件 {name}")
    build = dict(line.split("=", 1) for line in (version / "BUILD.txt").read_text().splitlines())
    machine = {"aarch64": "arm64", "x86_64": "amd64"}.get(platform.machine())
    if platform.system() != "Linux" or machine is None or build["goarch"] != machine or build["goos"] != "linux":
        raise ValueError("发行包与运行验收的 Linux 架构不匹配")
    if not re.fullmatch(r"[0-9a-f]{40}", build["revision"]):
        raise ValueError("发行包构建清单缺少完整服务端提交")
    return build


def fixture_profiles(fixtures):
    manifest = read_json(fixtures / "manifest.json")
    check("v9 样本版本", ("v9", C_COMMIT), (manifest["fixture"], manifest["c_commit"]))
    v8 = fixtures.parent / "v8"
    filenames = {"manifest.json", "encrypted-transfer.json", "file-restore-virtual.json"}
    check("v8 引用清单", sorted(filenames), sorted(manifest["v8_sha256"]))
    for filename in sorted(filenames):
        check(f"v8 {filename} SHA-256", manifest["v8_sha256"][filename], sha256(v8 / filename))
    return (v8, read_json(v8 / "encrypted-transfer.json")["profiles"]["copy-encryption"],
            read_json(v8 / "file-restore-virtual.json")["profiles"]["virtual"])


@dataclass(frozen=True)
class Release:
    launcher: Path
    version: Path
    implementation: str

    @property
    def root(self):
        return self.version.parent

    def invoke(self, action, env, *options, expected=0, contains=None):
        prefix = [self.launcher, "--version-dir", self.version, "--implementation", self.implementation, action]
        return command([*prefix, *options], env=env, expected=expected, contains=contains, cwd=self.root)

    def configure(self):
        configure(self.root / "conf", 8082, go=self.implementation == "go", overrides={})

    @contextmanager
    def running(self, env):
        self.configure()
        self.invoke("check", env)
        self.invoke("start", env)
        try:
            processes = {"seaf-server": "seaf-server"}
            if self.implementation == "go":
                processes = {"seafile-controller": "seafile-controller", "seaf-server": "seaf-server-go",
                             "fileserver": "fileserver"}
            observed = {}
            for name, binary in processes.items():
                pid = int((self.root / f"pids/{name}.pid").read_text())
                path = (self.version / f"seafile/bin/{binary}").resolve(strict=True)
                check("发行服务实际可执行文件", str(path), str(Path(f"/proc/{pid}/exe").resolve(strict=True)))
                observed[name] = str(path)
            protocol = request(FILES + "/protocol-version")
            check("已安装 HTTP 就绪", {"version": 2}, json.loads(protocol) if isinstance(protocol, bytes) else protocol)
            print(json.dumps({"implementation": self.implementation, "executables": observed}), flush=True)
            yield CompatClient(str(self.version / "runtime/seafile.sock"))
        finally:
            self.invoke("stop", env)


def prepare(args, root, dav_port):
    v8, encrypted, virtual = fixture_profiles(args.fixtures)
    v2 = load_fixtures(v8)
    prepare_copy(v8, v2, root, encrypted)
    restore_archive(v8, root, virtual["archive"])
    seed_databases(root, substitute(virtual["seed"], virtual["symbols"]))
    (root / "data").rename(root / "seafile-data")
    (root / "conf").mkdir()
    (root / "seafile.conf").rename(root / "conf/seafile.conf")
    (root / "conf/seafdav.conf").write_text(
        f"[WEBDAV]\nenabled=true\nhost={HOST}\nport={dav_port}\nshow_repo_id=true\n", encoding="utf-8",
    )
    go_version = root / "go-release"
    build = install_archive(args.archive, args.sha256, go_version)
    (go_version / "seahub").symlink_to(args.seahub, target_is_directory=True)
    c_version = root / "c-release"
    shutil.copytree(args.c_dir, c_version, symlinks=True)
    for binary in BASELINE_BINARIES:
        path = c_version / "seafile/bin" / binary
        if not path.is_file() or not os.access(path, os.X_OK):
            raise ValueError(f"C 发行树缺少 {binary}")
    launcher = go_version / "seafile/bin/seafile-sqlite"
    go, baseline = Release(launcher, go_version, "go"), Release(launcher, c_version, "c")
    init_env = {**os.environ, "PYTHONPATH": os.pathsep.join(
        (str(args.seahub / "thirdpart"), os.environ.get("PYTHONPATH", "")))}
    command([args.seahub_python, go_version / "init.py", go_version], env=init_env)
    config = root / "conf/seahub_settings.py"
    with config.open("a", encoding="utf-8") as settings:
        settings.write(f"\nALLOWED_HOSTS = [{HOST!r}, 'localhost']\nFILE_SERVER_ROOT = {FILES!r}\n"
                       f"ENABLE_NOTIFICATION_SERVER = True\nNOTIFICATION_SERVER_URL = {NOTIFICATION!r}\n")
    return go, baseline, build, encrypted, virtual


def layout(root, directory):
    directory.mkdir()
    (directory / "data").symlink_to(root / "seafile-data", target_is_directory=True)
    return directory


def service_env(args):
    path = os.pathsep.join((str(args.dav_python.parent), os.environ.get("PATH", os.defpath)))
    return {**os.environ, "PATH": path, "PYTHONPATH": args.dav_pythonpath, "JWT_PRIVATE_KEY": JWT_KEY,
            "SITE_ROOT": "/", "ENABLE_NOTIFICATION_SERVER": "true", "INNER_NOTIFICATION_SERVER_URL": NOTIFICATION,
            "SEAFDAV_WORKERS": "1", "SEAFILE_LOG_TO_STDOUT": "true"}


def webdav(port, method, path="", payload=None):
    auth = b64encode(f"{OWNER}:{PASSWORD}".encode()).decode()
    headers = {"Authorization": f"Basic {auth}"}
    if method == "PROPFIND":
        headers["Depth"] = "1"
    with closing(HTTPConnection(HOST, port, timeout=5)) as connection:
        connection.request(method, "/seafdav/" + path, body=payload, headers=headers)
        with connection.getresponse() as response:
            return response.status, response.read()


def dav_ready(port):
    try:
        return webdav(port, "PROPFIND")[0] == 207
    except ConnectionRefusedError:
        return False


def dav_write(port, repo, payload, status):
    path = f"{quote(REPO_NAME)}-{repo[:6]}/{quote(DAV_FILE)}"
    check("安装后 DAV PUT 状态", status, webdav(port, "PUT", path, payload)[0])
    status, actual = webdav(port, "GET", path)
    check("安装后 DAV GET 状态", 200, status)
    check("安装后 DAV GET 内容", digest(payload).hexdigest(), digest(actual).hexdigest())


@contextmanager
def consumers(args, release, workspace, label, env, dav_port, *, dav=False):
    hub_path = os.pathsep.join(part for part in (str(args.seahub), str(args.seahub / "thirdpart"),
                                                os.environ.get("PYTHONPATH", "")) if part)
    shared = {**env, "SEAFILE_CENTRAL_CONF_DIR": str(release.root / "conf"),
              "SEAFILE_DATA_DIR": str(release.root / "seafile-data"),
              "SEAFILE_RPC_PIPE_PATH": str(release.version / "runtime"),
              "CCNET_CONF_DIR": str(release.root / "ccnet"), "SEAHUB_LOG_DIR": str(release.root / "logs"),
              "SEAHUB_DIR": str(args.seahub), "REDIS_HOST": HOST, "PYTHONDONTWRITEBYTECODE": "1"}
    hub_env = {**shared, "PYTHONPATH": hub_path}
    hub_cmd = [args.seahub_python, "-m", "gunicorn", "--bind", f"{HOST}:8000", "--workers", "1",
               "seahub.wsgi:application"]
    dav_env = {**shared, "SEAFDAV_CONF": str(release.root / "conf/seafdav.conf")}
    dav_cmd = [args.dav_python, "-m", "wsgidav.server.server_cli", "--server", "gunicorn", "--root", "/",
               "--host", HOST, "--port", str(dav_port), "--pid", str(release.root / "pids/seafdav.pid"),
               "--log-file", str(workspace / f"dav-{label}.log")]
    dav_process = (child(dav_cmd, workspace / f"dav-{label}-console.log", dav_env, workspace)
                   if dav and release.implementation == "c" else nullcontext(None))
    with dav_process as dav_worker, child(hub_cmd, workspace / f"seahub-{label}.log", hub_env, args.seahub) as hub:
        ready(HUB + "/api2/ping/", "pong", hub)
        if dav:
            await_condition(lambda: dav_ready(dav_port), dav_worker)
        yield


def database(root, statement, parameters=()):
    path = root / "seafile-data/seafile.db"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return db.execute(statement, parameters).fetchall()


def frozen_state(root):
    databases = {name: root / relative.replace("data/", "seafile-data/", 1)
                 for name, relative in DATABASES.items()}
    databases["seahub.db"] = root / "seahub.db"
    rows = {}
    for name, path in databases.items():
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            rows[name] = digest("\n".join(db.iterdump()).encode()).hexdigest()
    storage = root / "seafile-data/storage"
    objects = {path.relative_to(storage).as_posix(): sha256(path) for path in storage.rglob("*") if path.is_file()}
    return rows, objects


def snapshot_probe(go, baseline, workspace, env, repo, before):
    grab = go.version / "seafile/bin/seafile-sqlite-snapshot"
    archive, restored = workspace / "instance.tar.gz", workspace / "restored"
    state = frozen_state(go.root)
    published = command([grab, "backup", go.root, archive]).split()[0]
    check("实例快照发布 SHA-256", sha256(archive), published)
    command([grab, "restore", archive, restored, "--sha256", published])
    check("新路径恢复数据库及对象", state, frozen_state(restored))
    version = restored / baseline.version.name
    shutil.copytree(baseline.version, version, symlinks=True, ignore=shutil.ignore_patterns("runtime"))
    retained = Release(go.launcher, version, "c")
    with retained.running(env) as rpc:
        check("新路径 C 启动后原 head", [(before,)], database(restored,
              "SELECT commit_id FROM Branch WHERE repo_id=? AND name='master'", (repo,)))
        if expect(rpc, "seafile_get_file_id_by_path", repo, "/c-source.txt") is None:
            raise ValueError("快照恢复后的 C 核心无法读取文件")


def encrypted_read(rpc, core_layout, profile, name="/aes3-source.txt"):
    symbols = profile["symbols"]
    source = next(step["files"]["source"] for step in profile["steps"]
                  if step["name"] == "same-library-copy-keeps-block-id")
    repo = symbols["aes3"]
    check("解锁 v8 AES v3 样本", 0, expect(rpc, "seafile_set_passwd", repo, symbols["owner"], symbols["pass3"]))
    response = call_raw(rpc, ["seafile_get_decrypt_key", repo, symbols["owner"]])
    return inspect_file(core_layout, repo, head(core_layout, repo), name, source["sha256"],
                        response=response, encryption_version=source["encryption_version"], verify_blocks=True)


def virtual_checks(rpc, root, core_layout, profile, *, restore=False):
    symbols = profile["symbols"]
    steps = {step["name"]: step for step in profile["steps"]}
    if restore:
        for name in ("restore-empty-file-on-virtual-path", "old-directory-is-restored-on-virtual-path"):
            method, *args = substitute(steps[name]["rpc"], symbols)
            check(name, 0, expect(rpc, method, *args))
    for name in ("origin-observes-virtual-recovery", "origin-observes-whole-recovered-directory"):
        spec = steps[name]
        method, *args = substitute(spec["rpc"], symbols)
        await_condition(lambda: expect(rpc, method, *args) == spec["await_ret"])
        view_path = args[-1].removeprefix("/work")
        check("虚拟视图读取恢复内容", spec["await_ret"],
              expect(rpc, method, symbols["virtual"], view_path))
    projections = virtual_projections(core_layout, {"view": symbols["virtual"]})
    view = projections["view"]
    check("虚拟视图及 base commit 收敛", (True, True), (view["matches_base"], view["matches_origin"]))
    if restore:
        def stats():
            query = ("SELECT size, file_count FROM RepoSize s JOIN RepoFileCount USING(repo_id) "
                     "JOIN Branch b USING(repo_id) WHERE s.repo_id=? AND b.name='master' AND s.head_id=b.commit_id")
            return {name: [list(row) for row in database(root, query, (symbols[name],))]
                    for name in ("origin", "virtual")}
        await_condition(lambda: stats() == profile["stored_stats"])


def check_stopped(release):
    with closing(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)) as client:
        if client.connect_ex(str(release.version / "runtime/seafile.sock")) == 0:
            raise ValueError("拒绝接管后仍有活跃 RPC")
    with closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as client:
        if client.connect_ex((HOST, 8082)) == 0:
            raise ValueError("拒绝接管后仍有活跃 HTTP")


def failed_start(release, env, name):
    release.configure()
    binary = release.version / "seafile/bin" / name
    held = binary.with_suffix(".v9-unavailable")
    binary.rename(held)
    try:
        release.invoke("start", env, expected=1)
        check_stopped(release)
    finally:
        held.rename(binary)


def queue(root):
    return database(root, "SELECT repo_id, head_id FROM GoFileWriteQueue ORDER BY repo_id")


def enqueue_closed_instance(root, repo, commit):
    with closing(sqlite3.connect(root / "seafile-data/seafile.db")) as db, db:
        db.execute("INSERT INTO GoFileWriteQueue(repo_id, head_id) VALUES (?, ?)", (repo, commit))


def maintain(go, env, repo):
    payload = b"isolated v9 orphan block for the installed GC command"
    oid = sha1(payload).hexdigest()
    orphan = go.root / f"seafile-data/storage/blocks/{repo}/{oid[:2]}/{oid[2:]}"
    orphan.parent.mkdir(parents=True, exist_ok=True)
    with orphan.open("xb") as output:
        output.write(payload)
    before = frozen_state(go.root)
    for subcommand, flags in (("fsck", ()), ("gc", ("-C",)), ("gc", ("-D", "-R", "-V"))):
        output = go.invoke(subcommand, env, "--", *flags, repo)
        if any(term in output for term in (" is damaged", " is missing", " is corrupted")):
            raise ValueError(f"发行版离线 {subcommand} 报告损坏\n{output[-3000:]}")
        check(f"发行版离线 {subcommand} 只读状态", before, frozen_state(go.root))
    go.invoke("gc", env, "--", "-R", repo)
    check("实际回收孤立块", False, orphan.exists())
    _, objects = frozen_state(go.root)
    removed = set(before[1]) - set(objects)
    if not removed or any(not name.startswith((f"blocks/{repo}/", f"fs/{repo}/")) for name in removed):
        raise ValueError("GC 删除了所选库可回收存储之外的对象")
    check("GC 保留对象摘要", {name: before[1][name] for name in objects}, objects)


def create(rpc, name):
    return expect(rpc, "seafile_create_repo", name, "SQLite v9 installed release fixture", OWNER,
                  None, 2, None, None)


def run_case(args, workspace):
    root = workspace / "instance root"
    dav_port = reserve_port({8000, 8082, 8083})
    go, baseline, build, encrypted, virtual = prepare(args, root, dav_port)
    core_layout = layout(root, workspace / "compat-data")
    env = service_env(args)
    devices = (Device(workspace, "left"), Device(workspace, "right"))
    main_payload = b"C writes into the original version before the SQLite release upgrade\n" * 2048
    expected = {"c-source.txt": main_payload}
    observations = {}
    args.notification = go.version / "seafile/bin/notification-server"
    print(json.dumps({"fixture": "v9", "c_revision": C_COMMIT, "go_build": build,
                      "archive_sha256": args.sha256, "c_sha256": {
                          name: sha256(baseline.version / f"seafile/bin/{name}") for name in BASELINE_BINARIES}}),
          flush=True)
    with resources(args, root, workspace):
        with baseline.running(env) as rpc, consumers(args, baseline, workspace, "c-initial", env, dav_port):
            check("C 创建真实 Seahub 测试账号", 0, expect(rpc, "add_emailuser", OWNER, PASSWORD, 0, 1))
            repo = create(rpc, REPO_NAME)
            upload(repo, login(), "c-source.txt", main_payload)
            before = head(core_layout, repo)
            encrypted_read(rpc, core_layout, encrypted)
            trash = create(rpc, "SQLite v9 retained trash")
            upload(trash, login(), "recover.txt", b"retained from the original C installation\n")
            trash_head = head(core_layout, trash)
            check("C 软删另一个库", "success", request(f"{HUB}/api2/repos/{trash}/", token=login(), method="DELETE"))

        snapshot_probe(go, baseline, workspace, env, repo, before)
        failed_start(go, env, "seaf-server-go")

        with go.running(env) as rpc, consumers(args, go, workspace, "go-install", env, dav_port, dav=True):
            check("安装 Go 后仍使用 C 已写 head", before, head(core_layout, repo))
            web_download(repo, login(), "c-source.txt", main_payload)
            check("Go 保留 C 回收站 head", [(trash_head,)], database(root,
                  "SELECT head_id FROM RepoTrash WHERE repo_id=?", (trash,)))
            old_encrypted = encrypted_read(rpc, core_layout, encrypted)
            symbols = encrypted["symbols"]
            aes = symbols["aes3"]
            expect(rpc, "seafile_copy_file", aes, "/", '["aes3-source.txt"]', aes, "/",
                   '["v9-go-copy.txt"]', symbols["owner"], 0, 1)
            check("Go 加密复制保留明文和块 ID", old_encrypted,
                  encrypted_read(rpc, core_layout, encrypted, "/v9-go-copy.txt"))
            virtual_checks(rpc, root, core_layout, virtual, restore=True)
            expected[DAV_FILE] = b"written using the installed Go WebDAV service\n"
            dav_write(dav_port, repo, expected[DAV_FILE], 201)
            expected["go-update.txt"] = b"Seahub uploads to the installed Go fileserver\n"
            upload(repo, login(), "go-update.txt", expected["go-update.txt"])
            client_writes(args, devices, core_layout, repo, expected, observations)
            verify_stats(core_layout, repo, expected)
            await_condition(lambda: queue(root) == [])
            before_trash = head(core_layout, repo)
            check("Go 软删主库并保留可恢复状态", "success",
                  request(f"{HUB}/api2/repos/{repo}/", token=login(), method="DELETE"))

        with go.running(env) as rpc, consumers(args, go, workspace, "go-restart", env, dav_port):
            restore_library(args, devices, core_layout, repo, expected, before_trash)
            virtual_checks(rpc, root, core_layout, virtual)
            verify_stats(core_layout, repo, expected)
            check("设置仅保留 head", 0, expect(rpc, "set_repo_history_limit", repo, 0))
            await_condition(lambda: queue(root) == [])
            committed = head(core_layout, repo)

        enqueue_closed_instance(root, repo, committed)
        baseline.configure()
        baseline.invoke("start", env, expected=1, contains="Go file write queue still contains")
        check_stopped(baseline)
        with go.running(env):
            await_condition(lambda: queue(root) == [])
            verify_stats(core_layout, repo, expected)
        check("停止写入后队列为空、最新 head 可接管", ([], committed), (queue(root), head(core_layout, repo)))
        maintain(go, env, repo)
        failed_start(baseline, env, "seaf-server")

        with baseline.running(env) as rpc, consumers(args, baseline, workspace, "c-takeover", env, dav_port, dav=True):
            check("C 接管保留 Go head", committed, head(core_layout, repo))
            auth = login()
            history = request(f"{HUB}/api2/repos/{repo}/history/", token=auth)
            check("C 接管后的历史保留边界", [committed], [item["id"] for item in history["commits"]])
            encrypted_read(rpc, core_layout, encrypted, "/v9-go-copy.txt")
            virtual_checks(rpc, root, core_layout, virtual)
            check("C 接管保留原回收站 head", [(trash_head,)], database(root,
                  "SELECT head_id FROM RepoTrash WHERE repo_id=?", (trash,)))
            check("C 恢复跨版本保存的回收站库", {"success": True},
                  request(f"{HUB}/api/v2.1/deleted-repos/", token=auth,
                          body=f"repo_id={trash}".encode(), headers={"Content-Type": "application/x-www-form-urlencoded"}))
            web_download(trash, auth, "recover.txt", b"retained from the original C installation\n")
            for name, payload in expected.items():
                web_download(repo, auth, name, payload)
            with desktops(args, devices):
                expected[DAV_FILE] = b"C WebDAV updates the file uploaded through Go\n"
                dav_write(dav_port, repo, expected[DAV_FILE], 204)
                expected["c-web-takeover.txt"] = b"C Seahub writes again through the retained fileserver\n"
                upload(repo, auth, "c-web-takeover.txt", expected["c-web-takeover.txt"])
                converge(devices, expected)
                expected["desktop-takeover.txt"] = b"desktop writes again after rolling back to C\n"
                (devices[0].worktree / "desktop-takeover.txt").write_bytes(expected["desktop-takeover.txt"])
                converge(devices, expected)
                web_download(repo, auth, "desktop-takeover.txt", expected["desktop-takeover.txt"])
                verify_stats(core_layout, repo, expected)
    print("v9 已安装发行包完成同数据 C → Go → C、快照恢复、启停失败与重试、维护、Web/客户端/WebDAV", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixtures", "archive", "c-dir", "seahub", "seahub-python", "dav-python", "client"):
        parser.add_argument("--" + name, required=True, type=Path)
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--dav-pythonpath", required=True)
    args = parser.parse_args()
    try:
        for name in ("fixtures", "archive", "c_dir", "seahub", "seahub_python", "dav_python", "client"):
            setattr(args, name, getattr(args, name).absolute())
        with TemporaryDirectory(prefix="sf-v9-", dir="/tmp") as directory:
            workspace = Path(directory)
            try:
                run_case(args, workspace)
            except (KeyError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError):
                for log in sorted((*workspace.glob("*.log"), *workspace.glob("*/logs/sqlite-launch.log"))):
                    print(f"{log.name}\n{log.read_text(errors='replace')[-2600:]}", file=sys.stderr)
                raise
    except (KeyError, OSError, ValueError, sqlite3.Error, subprocess.SubprocessError) as error:
        parser.exit(1, f"v9 已安装发行验收失败 {error}\n")


if __name__ == "__main__":
    main()
