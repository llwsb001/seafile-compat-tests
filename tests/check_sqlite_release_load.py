#!/usr/bin/env python3
"""Measure installed SQLite builds with real Seahub and two desktop clients."""

import argparse
from collections import defaultdict
from contextlib import closing, contextmanager, nullcontext
from dataclasses import asdict, dataclass
import fcntl
from hashlib import file_digest, sha256, shake_256
import json
import math
import os
from pathlib import Path
import platform
import shutil
import sqlite3
from struct import Struct
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from threading import Event, Thread
import time
from urllib.parse import urlencode

from check_fileserver_seahub import (
    FILES, HOST, HUB, JWT_KEY, MIB, NOTIFICATION, OWNER, PASSWORD, Device,
    converge, desktops, login, request, resources, seahub_server, stack,
    upload, verify_stats, web_download,
)
from check_fileserver_sync_client import await_condition, expect, head
from compare_fileserver import await_http, configure, virtual_projections
from compare_permissions import load_scenarios, prepare
from compare_share_writes import BASELINE_COMMIT, RecordingClient, check, open_readonly, rpc_socket_ready


OUTSIDER = "release-load-reader@example.test"
BINARIES = (
    "seaf-server-go", "fileserver", "seafile-controller", "seaf-fsck",
    "seafserv-gc", "notification-server", "seafile-sqlite",
)
RATIO_GATES = {
    "web_upload_ms": "max_p95_ratio", "web_download_ms": "max_p95_ratio",
    "sync_batch_ms": "max_p95_ratio", "virtual_convergence_ms": "max_p95_ratio",
    "runtime_rss_mib": "max_p95_ratio", "web_upload_mib_per_s": "min_p50_ratio",
    "web_download_mib_per_s": "min_p50_ratio", "sync_batch_mib_per_s": "min_p50_ratio",
}
ABSOLUTE_GATES = {
    "runtime_rss_mib": "max", "sqlite_lock_ms": "p95",
    "sqlite_busy_rate": "max", "go_queue_depth": "max",
}


@dataclass(frozen=True)
class Profile:
    rounds: int = 3
    seconds: int = 180
    web_mib: int = 24
    sync_files: int = 64
    sync_kib: int = 4
    poll_ms: int = 50
    lock_probe_ms: int = 500
    lock_timeout_ms: int = 250


SMOKE = Profile(rounds=1, seconds=1, web_mib=2, sync_files=4)


def digest(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def existing(value):
    try:
        return Path(value).resolve(strict=True)
    except OSError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def installed_release(args):
    check("候选归档 SHA-256", args.archive_sha256, digest(args.archive))
    with tarfile.open(args.archive, "r:gz") as archive:
        members = {member.name.removeprefix("./"): member for member in archive.getmembers()}
        for name in ("BUILD.txt", "SHA256SUMS"):
            member = members[name]
            if not member.isfile():
                raise ValueError(f"归档中的 {name} 必须是文件")
            with archive.extractfile(member) as file:
                check(f"已安装 {name}", file_digest(file, "sha256").hexdigest(), digest(args.go_install / name))
    manifest = (args.go_install / "SHA256SUMS").read_text()
    hashes = {path: checksum for checksum, path in (line.split("  ", 1) for line in manifest.splitlines())}
    for binary in BINARIES:
        rel = f"seafile/bin/{binary}"
        path = args.go_install / rel
        if not path.is_file() or path.is_symlink() or not os.access(path, os.X_OK):
            raise ValueError(f"缺少候选可执行文件 {rel}")
        check(f"已安装 {binary} SHA-256", hashes[rel], digest(path))
    metadata = dict(line.split("=", 1) for line in (args.go_install / "BUILD.txt").read_text().splitlines())
    check("候选系统", "linux", metadata["goos"])
    check("候选架构", {"x86_64": "amd64", "aarch64": "arm64"}[platform.machine()], metadata["goarch"])
    binary_hashes = {name: hashes[f"seafile/bin/{name}"] for name in BINARIES}
    return {"archive_sha256": args.archive_sha256, "build": metadata, "binary_sha256": binary_hashes}


def host_details():
    paths = {name: Path("/sys/fs/cgroup") / name for name in ("cpu.max", "memory.max")}
    return {
        "machine": platform.machine(), "hostname": platform.node(), "kernel": platform.release(),
        "cpus_allowed": sorted(os.sched_getaffinity(0)),
        **{name: path.read_text().strip() if path.is_file() else None for name, path in paths.items()},
    }


def summarize(rounds):
    values = defaultdict(list)
    for result in rounds:
        for name, series in result["samples"].items():
            values[name].extend(series)
    summary = {}
    for name, series in values.items():
        ordered = sorted(series)
        count = len(ordered)
        summary[name] = {"count": count, "p50": ordered[math.ceil(count * 0.5) - 1],
                         "p95": ordered[math.ceil(count * 0.95) - 1], "max": ordered[-1]}
    return summary


def test_limits(baseline, candidate, limits):
    expected_metrics = set(RATIO_GATES) | set(ABSOLUTE_GATES)
    check("门槛指标", sorted(expected_metrics), sorted(limits))
    failures = []
    for name, values in limits.items():
        expected_keys = {RATIO_GATES[name]} if name in RATIO_GATES else set()
        if name in ABSOLUTE_GATES:
            expected_keys.add("max")
        check(f"{name} 门槛字段", sorted(expected_keys), sorted(values))
        for key, limit in values.items():
            if type(limit) not in (int, float) or not math.isfinite(limit) or limit < 0 or (key != "max" and limit == 0):
                raise ValueError(f"{name} {key} 的门槛数值无效")
            if key == "max":
                actual = candidate[name][ABSOLUTE_GATES[name]]
                passes = actual <= limit
            else:
                direction, percentile, _ = key.split("_")
                denominator = baseline[name][percentile]
                if denominator <= 0:
                    raise ValueError(f"{name} 的 C 基线必须大于零")
                actual = candidate[name][percentile] / denominator
                passes = actual <= limit if direction == "max" else actual >= limit
            if not passes:
                failures.append({"metric": name, "gate": key, "actual": actual, "limit": limit})
    return failures


def init_instance(args, root, workspace):
    fixtures = args.fixtures.parent / "v2"
    snapshot, _ = load_scenarios(fixtures, "permissions")
    prepare(fixtures, snapshot, root)
    hub_db = workspace / "seahub.db"
    if args.seahub_db:
        with closing(sqlite3.connect(args.seahub_db.as_uri() + "?mode=ro", uri=True)) as seed, closing(
            sqlite3.connect(hub_db),
        ) as target:
            seed.backup(target)
    (root / "seahub_settings.py").write_text(
        f'DATABASES = {{"default": {{"ENGINE": "django.db.backends.sqlite3", "NAME": {str(hub_db)!r}}}}}\n'
        f'ALLOWED_HOSTS = ["{HOST}", "localhost"]\nFILE_SERVER_ROOT = {FILES!r}\n'
        f'ENABLE_NOTIFICATION_SERVER = True\nNOTIFICATION_SERVER_URL = {NOTIFICATION!r}\n', encoding="utf-8",
    )


def executable(pid):
    return Path(f"/proc/{pid}/exe").resolve(strict=True)


@contextmanager
def runtime(args, root, workspace, *, go):
    if not go:
        with stack(args, root, workspace, "c", go=False) as (rpc, pid):
            check("C 实际运行二进制", str(args.baseline), str(executable(pid)))
            yield rpc, {"core_http": pid}
        return
    release = root / "release"
    bin_dir = release / "seafile/bin"
    rpc_dir = release / "runtime"
    endpoint = rpc_dir / "seafile.sock"
    if not release.exists():
        shutil.copytree(args.go_install / "seafile/bin", bin_dir)
        configure(root, 8082, go=True, overrides={})
        config = root / "conf"
        config.mkdir()
        (root / "seafile.conf").rename(config / "seafile.conf")
        (root / "seafile.conf").symlink_to("conf/seafile.conf")
        (root / "data").rename(root / "seafile-data")
        (root / "data").symlink_to("seafile-data", target_is_directory=True)
    env = {**os.environ, "ENABLE_NOTIFICATION_SERVER": "true", "SITE_ROOT": "/",
           "INNER_NOTIFICATION_SERVER_URL": NOTIFICATION, "JWT_PRIVATE_KEY": JWT_KEY}
    command = [bin_dir / "seafile-sqlite", "--version-dir", release]
    subprocess.run([*command, "start"], env=env, check=True, timeout=60)
    try:
        await_condition(lambda: rpc_socket_ready(endpoint))
        await_http(8082)
        components = {"seafile-controller": "seafile-controller.pid", "seaf-server-go": "seaf-server.pid",
                      "fileserver": "fileserver.pid"}
        pids = {binary: int((root / "pids" / name).read_text()) for binary, name in components.items()}
        for binary, pid in pids.items():
            check(f"{binary} 实际运行路径", str(bin_dir / binary), str(executable(pid)))
        with seahub_server(args, root, workspace, "go", rpc_dir, env):
            yield RecordingClient(str(endpoint)), pids
    finally:
        subprocess.run([*command, "stop"], env=env, check=True, timeout=60)


def rss(pid, field="VmRSS"):
    status = Path(f"/proc/{pid}/status").read_text()
    value = next((line.split()[1] for line in status.splitlines() if line.startswith(field + ":")), None)
    if value is None:
        raise ValueError(f"/proc/{pid}/status 缺少 {field}")
    return int(value) / 1024


POSIX_FLOCK = Struct("@hhqqi4x")
SQLITE_PENDING_BYTE = 0x40000000
SQLITE_WAL_WRITE_LOCK = 120


def has_writer(path, start, length):
    # F_GETLK checks for a conflicting write lock without acquiring a lock.
    probe = POSIX_FLOCK.pack(fcntl.F_RDLCK, os.SEEK_SET, start, length, 0)
    try:
        with path.open("rb") as file:
            observed = fcntl.fcntl(file, fcntl.F_GETLK, probe)
    except FileNotFoundError:
        return False
    return POSIX_FLOCK.unpack(observed)[0] == fcntl.F_WRLCK


def lock_probe(database, timeout_ms):
    started = time.perf_counter()
    deadline = started + timeout_ms / 1000
    wal_locks = database.with_name(database.name + "-shm")
    while has_writer(database, SQLITE_PENDING_BYTE, 2) or has_writer(wal_locks, SQLITE_WAL_WRITE_LOCK, 1):
        if time.perf_counter() >= deadline:
            return (time.perf_counter() - started) * 1000, True
        time.sleep(0.005)
    return (time.perf_counter() - started) * 1000, False


@contextmanager
def monitor(root, pids, profile, *, sample_queue):
    stopped = Event()
    observations, errors = [], []

    def observe():
        start = time.perf_counter()
        lock_at = 0
        path = root / "data/seafile.db"
        try:
            connection = closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                                                 timeout=profile.lock_timeout_ms / 1000)) if sample_queue else nullcontext()
            with connection as db:
                while not stopped.is_set():
                    point = {"t_ms": (time.perf_counter() - start) * 1000,
                             "rss_mib": {name: rss(pid) for name, pid in pids.items()}}
                    if sample_queue:
                        point["queue_depth"] = db.execute("SELECT count(*) FROM GoFileWriteQueue").fetchone()[0]
                    if point["t_ms"] >= lock_at:
                        point["lock_ms"], point["sqlite_busy"] = lock_probe(path, profile.lock_timeout_ms)
                        lock_at = point["t_ms"] + profile.lock_probe_ms
                    observations.append(point)
                    stopped.wait(profile.poll_ms / 1000)
        except (ValueError, OSError, sqlite3.Error) as error:
            errors.append(error)

    thread = Thread(target=observe)
    thread.start()
    try:
        yield observations
    finally:
        stopped.set()
        thread.join()
    if errors:
        raise ValueError(f"采样器失败：{errors[0]}") from errors[0]
    if not observations:
        raise ValueError("采样器未记录运行中的进程")


def file_id(rpc, repo, path):
    return expect(rpc, "seafile_get_file_id_by_path", repo, path)


def virtual_write(root, rpc, auth, origin, view, name, content, profile, *, go, queue_samples):
    started = time.perf_counter()
    upload(view, auth, name, content)
    view_file = file_id(rpc, view, "/" + name)
    if not view_file:
        raise ValueError("虚拟库发布后找不到文件")
    with (closing(open_readonly(root)) if go else nullcontext()) as db:
        while time.perf_counter() - started < 60:
            if file_id(rpc, origin, "/view/" + name) == view_file:
                projection = virtual_projections(root, {"view": view})["view"]
                pending = 0
                if go:
                    total, pending = db.execute(
                        "SELECT count(*), count(*) FILTER (WHERE repo_id IN (?, ?)) FROM GoFileWriteQueue",
                        (view, origin),
                    ).fetchone()
                    if queue_samples is not None:
                        queue_samples.append(total)
                if projection["matches_base"] and projection["matches_origin"] and not pending:
                    break
            time.sleep(profile.poll_ms / 1000)
        else:
            raise ValueError("虚拟库未与当前原库及 base commit 汇合")
    elapsed = (time.perf_counter() - started) * 1000
    token = expect(rpc, "seafile_web_get_access_token", view, view_file, "download", OWNER, 0)
    check("虚拟库发布字节", sha256(content).hexdigest(), sha256(request(FILES + f"/files/{token}/{name}")).hexdigest())
    return elapsed


def repeated_load(args, profile, root, workspace, rpc, pids, *, go):
    for user in (OWNER, OUTSIDER):
        check("创建负载账号", 0, expect(rpc, "add_emailuser", user, PASSWORD, 0, 1))
    outsider = request(HUB + "/api2/auth-token/", body=urlencode({"username": OUTSIDER, "password": PASSWORD}).encode(),
                       headers={"Content-Type": "application/x-www-form-urlencoded"})["token"]
    web, sync, origin = [expect(rpc, "seafile_create_repo", label, "release load", OWNER, None, 2, None, None)
                         for label in ("Web", "Desktop", "Virtual")]
    check("原库建子目录", 0, expect(rpc, "seafile_mkdir_with_parents", origin, "/", "view", OWNER))
    view = expect(rpc, "create_virtual_repo", origin, "/view", "view", "release load", OWNER, "")
    devices = (Device(workspace, "left"), Device(workspace, "right"))
    auth, expected = login(), {}
    samples = defaultdict(list)
    standalone = args.mode == "go-only"
    observed_queue = [] if standalone else None
    virtual_files, deleted = {}, []

    def cycle(index):
        name = f"web-{index}.bin"
        content = shake_256(f"sqlite-release-load-{name}".encode()).digest(profile.web_mib * MIB)
        up = upload(web, auth, name, content)
        try:
            down = web_download(web, auth, name, content)
        except ValueError as error:
            raise ValueError(f"已确认上传的 {name} 无法下载：{error}") from error
        check("删除已下载文件", 0, expect(rpc, "seafile_del_file", web, "/", json.dumps([name]), OWNER))
        check("已删除 Web 路径", None, file_id(rpc, web, "/" + name))
        deleted.append(name)

        old_head = head(root, sync)
        started = time.perf_counter()
        for device_index, device in enumerate(devices):
            for number in range(device_index, profile.sync_files, len(devices)):
                name = f"sync-{index}-{number}.bin"
                payload = shake_256(name.encode()).digest(profile.sync_kib * 1024)
                (device.worktree / name).write_bytes(payload)
                expected[name] = payload
        converge(devices, expected)
        sync_time = time.perf_counter() - started
        if head(root, sync) == old_head:
            raise ValueError("两个客户端收敛后 head 没有前进")
        verify_stats(root, sync, expected)

        projected_name = f"projected-{index}.txt"
        content = f"round {index}".encode()
        elapsed = virtual_write(root, rpc, auth, origin, view, projected_name, content, profile,
                                go=go, queue_samples=observed_queue)
        virtual_files[projected_name] = content
        request(HUB + f"/api2/repos/{sync}/", token=outsider, expected=403)
        request(FILES + f"/repo/{sync}/commit/HEAD",
                headers={"Seafile-Repo-Token": "no-access-fixture-token"}, expected=403)
        return {
            "web_upload_ms": up * 1000, "web_download_ms": down * 1000,
            "web_upload_mib_per_s": profile.web_mib / up, "web_download_mib_per_s": profile.web_mib / down,
            "sync_batch_ms": sync_time * 1000, "sync_batch_mib_per_s": (profile.sync_files * profile.sync_kib / 1024) / sync_time,
            "virtual_convergence_ms": elapsed,
        }

    with desktops(args, devices) as clients:
        for device, client in zip(devices, clients, strict=True):
            device.clone(client, sync)
        for device, client in zip(devices, clients, strict=True):
            await_condition(lambda: expect(client, "seafile_get_repo", sync) is not None)
            await_condition(device.notification_connected)
        cycle(-1)
        if standalone:
            observed_queue.clear()
        with monitor(root, pids, profile, sample_queue=go and not standalone) as observations:
            start, cycles = time.perf_counter(), 0
            while cycles < 2 or time.perf_counter() - start < profile.seconds:
                for name, value in cycle(cycles).items():
                    samples[name].append(value)
                cycles += 1
            wall_time = time.perf_counter() - start
        name = next(iter(expected))
        (devices[0].worktree / name).unlink()
        expected.pop(name)
        converge(devices, expected)
        verify_stats(root, sync, expected)
        check("已同步删除路径", None, file_id(rpc, sync, "/" + name))

    samples["runtime_rss_mib"] = [sum(point["rss_mib"].values()) for point in observations]
    samples["sqlite_lock_ms"] = [point["lock_ms"] for point in observations if "lock_ms" in point]
    samples["sqlite_busy_rate"] = [sum(point.get("sqlite_busy", False) for point in observations) / len(samples["sqlite_lock_ms"])]
    if go:
        samples["go_queue_depth"] = observed_queue if standalone else [point["queue_depth"] for point in observations]
        with closing(open_readonly(root)) as db:
            def empty():
                count = db.execute("SELECT count(*) FROM GoFileWriteQueue").fetchone()[0]
                if observed_queue is not None:
                    observed_queue.append(count)
                return count == 0

            started = time.monotonic()
            await_condition(empty)
        samples["queue_drain_ms"] = [(time.monotonic() - started) * 1000]
        if standalone:
            verify_stats(root, origin, virtual_files)
            verify_stats(root, view, virtual_files)
    report = {"cycles": cycles, "seconds": wall_time, "samples": dict(samples), "observations": observations,
              "peak_rss_mib": {name: rss(pid, "VmHWM") for name, pid in pids.items()},
              "executables": {name: str(executable(pid)) for name, pid in pids.items()}}
    state = {"repos": {"web": web, "sync": sync, "origin": origin, "view": view},
             "devices": devices, "files": expected, "virtual_files": virtual_files, "deleted": deleted,
             "sync_deleted": name}
    return report, state


def verify_go_restart(args, root, workspace, state, heads):
    web, sync, origin, view = (state["repos"][name] for name in ("web", "sync", "origin", "view"))
    for name in (web, sync, origin):
        result = subprocess.run(
            [root / "release/seafile/bin/seafile-sqlite", "--version-dir", root / "release", "fsck", "--", name],
            check=True, capture_output=True, text=True, timeout=60,
        )
        if any(text in result.stdout + result.stderr for text in (" is damaged", " is missing", " is corrupted")):
            raise ValueError(f"发行版 fsck 报告损坏：{result.stdout}{result.stderr}")
    check("停服后 head", heads, {repo: head(root, repo) for repo in heads})
    with closing(open_readonly(root)) as db:
        check("停服后 Go 队列", 0, db.execute("SELECT count(*) FROM GoFileWriteQueue").fetchone()[0])
    projection = virtual_projections(root, {"view": view})["view"]
    check("停服后视图对应 base 和原库 head", [True, True],
          [projection["matches_base"], projection["matches_origin"]])
    with runtime(args, root, workspace, go=True) as (rpc, pids), desktops(args, state["devices"]):
        check("重启后 head", heads, {repo: head(root, repo) for repo in heads})
        for name in state["deleted"]:
            check("重启后仍保留 Web 删除", None, file_id(rpc, web, "/" + name))
        check("重启后仍保留同步删除", None, file_id(rpc, sync, "/" + state["sync_deleted"]))
        auth = login()
        for name, content in state["virtual_files"].items():
            web_download(view, auth, name, content)
            web_download(origin, auth, "view/" + name, content)
        converge(state["devices"], state["files"])
        name = "after-restart.bin"
        content = b"SQLite release load after restart\n"
        (state["devices"][0].worktree / name).write_bytes(content)
        expected = {**state["files"], name: content}
        converge(state["devices"], expected)
        verify_stats(root, sync, expected)
        if head(root, sync) == heads[sync]:
            raise ValueError("重启后同步写入没有推进 head")
        check("重启后同步下载", sha256(content).hexdigest(), sha256(
            (state["devices"][1].worktree / name).read_bytes(),
        ).hexdigest())
        return {"offline_heads": heads, "verified_virtual_files": len(state["virtual_files"]),
                "verified_sync_files": len(state["files"]), "new_sync_head": head(root, sync),
                "executables": {name: str(executable(pid)) for name, pid in pids.items()}}


def round_measure(args, profile, *, go, failure=None):
    with TemporaryDirectory(prefix="sf-load-", dir="/tmp") as directory:
        workspace = Path(directory)
        root = workspace / "server"
        standalone = args.mode == "go-only"
        try:
            init_instance(args, root, workspace)
            with resources(args, root, workspace) as notification:
                with runtime(args, root, workspace, go=go) as (rpc, pids):
                    result, state = repeated_load(args, profile, root, workspace, rpc, pids, go=go)
                    if standalone:
                        heads = {repo: head(root, repo) for repo in state["repos"].values()}
                        check("通知进程实际路径", str(args.notification), str(executable(notification.pid)))
                        result["executables"]["notification-server"] = str(executable(notification.pid))
                with closing(open_readonly(root)) as db:
                    check("停服后的 SQLite 完整性", [("ok",)], db.execute("PRAGMA integrity_check").fetchall())
                if standalone:
                    result["restart"] = verify_go_restart(args, root, workspace, state, heads)
            return result
        except (ValueError, OSError, sqlite3.Error, subprocess.SubprocessError) as error:
            paths = (*root.glob("rpc-*/*.log"), *root.glob("logs/*.log"), *workspace.glob("*.log"),
                     *workspace.glob("*/config/logs/*.log"))
            logs = {str(log.relative_to(workspace)): log.read_text(errors="replace")[-5000:]
                    for log in sorted(paths)}
            if failure is not None:
                failure.update({"error": str(error), "logs": logs})
            for name, log in logs.items():
                print(f"{name}\n{log}")
            raise ValueError(f"{'Go' if go else 'C'} 负载阶段失败：{error}") from error


def check_go_rounds(profile, rounds):
    check("完成的 Go 轮次", profile.rounds, len(rounds))
    for index, result in enumerate(rounds, 1):
        if result["cycles"] < 2 or result["seconds"] < profile.seconds or not result["restart"]:
            raise ValueError(f"Go 第 {index} 轮的时长、循环数或重启验收未完成")
        if any(not result["samples"].get(name) for name in (*RATIO_GATES, *ABSOLUTE_GATES, "queue_drain_ms")):
            raise ValueError(f"Go 第 {index} 轮缺少负载样本")


def run_go(args):
    profile = SMOKE if args.smoke else Profile()
    rounds = []
    failures = []
    report = {"schema": 1, "mode": args.mode, "smoke": args.smoke, "host": host_details(),
              "profile": asdict(profile), "rounds": {"Go": rounds}, "failures": failures,
              "queue_sampling": "virtual convergence and drain checkpoints"}
    try:
        report["candidate"] = installed_release(args)
        report["input_sha256"] = {
            name: digest(path) for name, path in {
                "client": args.client, "seahub_python": args.seahub_python,
                "seahub_manage": args.seahub / "manage.py",
                "snapshot_manifest": args.fixtures.parent / "v2/manifest.json",
            }.items()
        }
        if args.seahub_db:
            report["input_sha256"]["seahub_db"] = digest(args.seahub_db)
        for index in range(profile.rounds):
            print(f"Go 第 {index + 1} 轮", flush=True)
            failure = {"round": index + 1}
            try:
                rounds.append(round_measure(args, profile, go=True, failure=failure))
            except ValueError:
                failures.append(failure)
                raise
        check_go_rounds(profile, rounds)
        report["summary"] = {"Go": summarize(rounds)}
    except (ValueError, OSError, KeyError, tarfile.TarError) as error:
        if not failures:
            failures.append({"error": str(error)})
        raise
    finally:
        with args.report.open("x", encoding="utf-8") as stream:
            json.dump(report, stream, indent=2, allow_nan=False)
            stream.write("\n")


def run(args):
    profile = SMOKE if args.smoke else Profile()
    paths = {key: getattr(args, key) for key in ("baseline", "client", "notification", "seahub_python")}
    paths.update({"seahub_manage": args.seahub / "manage.py", "seahub_settings": args.seahub / "seahub/settings.py",
                  "snapshot_manifest": args.fixtures.parent / "v2/manifest.json"})
    if args.seahub_db:
        paths["seahub_db"] = args.seahub_db
    inputs = {key: digest(path) for key, path in paths.items()}
    host = host_details()
    candidate = installed_release(args) if args.mode == "compare" else None
    limits = read_json(args.limits) if candidate and not args.smoke else None
    frozen = None
    if limits is not None:
        check("预先冻结的 C 报告 SHA-256", limits["c_report_sha256"], digest(args.c_report))
        frozen = read_json(args.c_report)
        for name, value in {"smoke": False, "mode": "baseline", "profile": asdict(profile), "host": host, "input_sha256": inputs}.items():
            check(f"C 基线 {name}", value, frozen[name])
        c_summary = frozen["summary"]["C"]
        test_limits(c_summary, {**c_summary, "go_queue_depth": {"max": 0}}, limits["metrics"])

    rounds, order = defaultdict(list), []
    for index in range(profile.rounds):
        arms = ["C"] if candidate is None else (["C", "Go"] if index % 2 == 0 else ["Go", "C"])
        for impl in arms:
            print(f"第 {index + 1} 轮 {impl}", flush=True)
            rounds[impl].append(round_measure(args, profile, go=impl == "Go"))
        order.append(arms)
    summary = {impl: summarize(results) for impl, results in rounds.items()}
    failures = []
    if limits is not None:
        failures = [{"reference": name, **failure}
                    for name, reference in (("frozen_C", frozen["summary"]["C"]), ("alternating_C", summary["C"]))
                    for failure in test_limits(reference, summary["Go"], limits["metrics"])]
    report = {"schema": 1, "mode": args.mode, "smoke": args.smoke, "host": host, "profile": asdict(profile),
              "c_source": BASELINE_COMMIT, "input_sha256": inputs, "candidate": candidate, "order": order,
              "rounds": rounds, "summary": summary, "limits": limits, "failures": failures}
    with args.report.open("x", encoding="utf-8") as stream:
        json.dump(report, stream, indent=2, allow_nan=False)
        stream.write("\n")
    if failures:
        raise ValueError(f"{len(failures)} 项性能门槛失败，见 {args.report}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", required=True, choices=("baseline", "compare", "go-only"))
    for name in ("fixtures", "client", "seahub", "seahub-python"):
        parser.add_argument("--" + name, required=True, type=existing)
    for name in ("baseline", "notification", "seahub-db", "go-install", "archive", "c-report", "limits"):
        parser.add_argument("--" + name, type=existing)
    parser.add_argument("--archive-sha256")
    parser.add_argument("--report", required=True, type=Path)
    parser.add_argument("--smoke", action="store_true")
    args = parser.parse_args()
    if platform.system() != "Linux":
        parser.error("需要 Linux 和 /proc")
    if args.mode in ("baseline", "compare") and not all((args.baseline, args.notification)):
        parser.error("基线和对照阶段需指定 --baseline 和 --notification")
    if args.mode == "compare" and not all((args.go_install, args.archive, args.archive_sha256)):
        parser.error("对照阶段需指定 --go-install、--archive 及 --archive-sha256")
    if args.mode == "compare" and not args.smoke and not all((args.c_report, args.limits)):
        parser.error("发行对照需指定候选测量前冻结的 --c-report 与 --limits")
    if args.report.exists():
        parser.error("--report 须为新的报告路径")
    if args.mode == "go-only":
        if not all((args.go_install, args.archive, args.archive_sha256)):
            parser.error("Go 独立阶段需指定 --go-install、--archive 及 --archive-sha256")
        args.notification = args.go_install / "seafile/bin/notification-server"
    try:
        if args.mode == "go-only":
            run_go(args)
        else:
            run(args)
    except (ValueError, KeyError, OSError, sqlite3.Error, subprocess.SubprocessError, tarfile.TarError) as error:
        parser.exit(1, f"SQLite 发行负载回放失败：{error}\n")


if __name__ == "__main__":
    main()
