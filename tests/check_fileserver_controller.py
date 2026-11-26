"""Exercise the Linux controller with both SQLite file service modes."""

import argparse
from contextlib import contextmanager
import os
from pathlib import Path
import shutil
import signal
import socket
import subprocess
from tempfile import TemporaryDirectory
import time
from urllib.error import HTTPError, URLError
from urllib.request import urlopen
from compare_fileserver import await_http, configure, http_request, reserve_port
from compare_permissions import call_raw, load_scenarios, prepare
from compare_read_rpc import CompatClient

def until(action, message, limit=17):
    deadline = time.monotonic() + limit
    while time.monotonic() < deadline:
        if result := action():
            return result
        time.sleep(0.08)
    raise RuntimeError(message)

def run(fixtures, c, go_core, go_http, controller_bin, *, with_seafdav=False):
    with TemporaryDirectory(prefix="ctl-") as tmp:
        root = Path(tmp)
        fixtures = fixtures.parent / "v2"
        data = root / "fixture"
        fixture, _ = load_scenarios(fixtures, "permissions")
        prepare(fixtures, fixture, data)
        package = root / "release" / "seafile" / "bin"
        package.mkdir(parents=True)
        logs = root / "logs"
        logs.mkdir()
        pids = root / "pids"
        rpc_endpoint = root / "release" / "runtime" / "seafile.sock"
        rpc_endpoint.parent.mkdir()
        for tool, src in {
            "seafile-controller": controller_bin,
            "seaf-server-go": go_core,
            "seaf-server": c,
            "fileserver": go_http,
        }.items():
            shutil.copyfile(src, package / tool)
            (package / tool).chmod(0o755)
        port = reserve_port(set())
        env = {**os.environ, "PATH": f"{package}{os.pathsep}{os.environ.get('PATH', os.defpath)}",
               "JWT_PRIVATE_KEY": "fixture-only-key", "ENABLE_NOTIFICATION_SERVER": "false",
               "SEAFILE_LOG_TO_STDOUT": "true", "ENABLE_GO_FILESERVER": "true",
               "SEAFILE_DATA_DIR": str(data / "data")}
        args = [str(package / "seafile-controller"),
                "-f", "-F", str(data), "-c", str(data / "ccnet"), "-d", str(data / "data"),
                "-l", str(logs), "-P", str(pids / "controller.pid")]
        def read_pid(name):
            try:
                return int((pids / f"{name}.pid").read_text())
            except (FileNotFoundError, ValueError):
                return 0
        def process(name):
            return until(lambda: read_pid(name), f"{name} has no PID")
        def verify_client():
            body = http_request(port, {"method":"GET", "path":"/protocol-version", "response":"json"}, {})
            assert body["http"]["body"] == {"version": 2}
            client = CompatClient(str(rpc_endpoint))
            assert call_raw(client, ["check_permission", "f2207773-8420-47d0-8f7c-dd8d7aeb1ea9", "owner@example.test"]).get("ret") == "rw"
            return client

        def dav_ready(port):
            try:
                with urlopen(f"http://127.0.0.1:{port}/seafdav/", timeout=1):
                    return False
            except HTTPError as response:
                return response.status == 401 and "Seafile Authentication" in response.headers.get("WWW-Authenticate", "")
            except (URLError, TimeoutError, ConnectionError):
                return False

        def listener_closed(port):
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=1):
                    return False
            except ConnectionRefusedError:
                return True

        @contextmanager
        def controller(go):
            configure(data, port, go=go, overrides={})
            with (logs / f"{go}.launch").open("w") as output, subprocess.Popen(args, env=env, stdout=output, stderr=subprocess.STDOUT) as ctl:
                try:
                    await_http(port, ctl)
                    # The HTTP child can accept requests before the controller
                    # has completed startup and begun supervising the children.
                    until(lambda: read_pid("controller") == ctl.pid, "controller did not finish startup")
                    yield ctl
                except Exception:
                    for log in logs.iterdir():
                        print(log.name, log.read_text()[-3000:])
                    raise
                finally:
                    if ctl.poll() is None:
                        ctl.terminate()
                        ctl.wait(timeout=20)
        with controller(False):
            core = process("seaf-server")
            assert Path(f"/proc/{core}/comm").read_text().strip() == "seaf-server"
            assert not read_pid("fileserver")
            verify_client()
            print("默认 C 核心和 C HTTP 已就绪", flush=True)
        subprocess.run(args + ["-t"], env=env, capture_output=True, text=True, timeout=10, check=True)
        with controller(True):
            core = process("seaf-server")
            fileserver = process("fileserver")
            assert Path(f"/proc/{core}/comm").read_text().strip() == "seaf-server-go"
            assert rpc_endpoint.stat().st_mode & 0o777 == 0o700
            verify_client()
            duplicate = subprocess.run(
                [str(go_core), "-f", "-F", str(data), "-c", str(data / "ccnet"),
                 "-d", str(data / "data"), "-p", str(rpc_endpoint.parent),
                 "-P", str(pids / "duplicate.pid"), "--enable-management-rpcs"],
                env=env, capture_output=True, text=True, timeout=10,
            )
            if duplicate.returncode == 0 or "already listening" not in duplicate.stderr:
                raise ValueError("重复启动未保护现有 socket")
            verify_client()
            os.kill(fileserver, signal.SIGKILL)
            until(lambda: read_pid("fileserver") not in (0, fileserver), "fileserver did not restart")
            assert read_pid("seaf-server") == core
            verify_client()
            fileserver = process("fileserver")
            os.kill(core, signal.SIGKILL)
            until(lambda: read_pid("seaf-server") not in (0, core) and read_pid("fileserver") not in (0, fileserver), "core did not restart with fresh HTTP")
            verify_client()
            print("显式 Go 组合已就绪且两个进程均能恢复", flush=True)
        remaining = {name: pid for name in ("controller", "seaf-server", "fileserver") if (pid := read_pid(name))}
        assert not remaining, f"停止后残留 PID {remaining}\n{(logs / 'True.launch').read_text()[-6000:]}"
        with controller(False):
            verify_client()
            print("Go 停止后 C 同库接管", flush=True)
        configure(data, port, go=True, overrides={})
        with subprocess.Popen(args, env={k: v for k, v in env.items() if k != "JWT_PRIVATE_KEY"}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as ctl:
            output, _ = ctl.communicate(timeout=20)
        assert ctl.returncode != 0 and "did not start" in output and "JWT_PRIVATE_KEY" in output, output
        assert not read_pid("seaf-server") and not read_pid("fileserver")
        print("缺失 JWT 配置有错误诊断且子进程已停止", flush=True)

        daemon_args = [arg for arg in args[:-2] if arg != "-f"]
        daemon_env = {**env, "SEAFILE_LOG_TO_STDOUT": "false", "SEAFILE_PIDFILE": str(pids / "controller.pid")}
        with (logs / "daemon-launch").open("w") as output:
            subprocess.run(daemon_args, env=daemon_env, stdout=output, stderr=subprocess.STDOUT,
                           timeout=10, check=True)
        daemon = process("controller")
        try:
            await_http(port)
            verify_client()
            assert (logs / "seafile.log").is_file() and (logs / "fileserver.log").is_file()
            controller_log = logs / "controller.log"
            controller_log.rename(logs / "controller.log.previous")
            os.kill(daemon, signal.SIGUSR1)
            until(controller_log.is_file, "SIGUSR1 未重新打开 controller.log")
        finally:
            os.kill(daemon, signal.SIGTERM)
            until(lambda: not any(read_pid(name) for name in ("controller", "seaf-server", "fileserver")),
                  "后台 controller 未清理 PID")
        print("默认后台启动参数也能启动和停止 Go 组合", flush=True)

        if with_seafdav:
            dav_port = reserve_port({port})
            (data / "seafdav.conf").write_text(
                f"[WEBDAV]\nenabled = true\nhost = 127.0.0.1\nport = {dav_port}\ndebug = true\n",
                encoding="utf-8",
            )
            with controller(True):
                until(lambda: dav_ready(dav_port), "真实 SeafDAV 没有返回 HTTP 认证要求", limit=25)
                core, fileserver, dav = (process(name) for name in ("seaf-server", "fileserver", "seafdav"))
                verify_client()
                os.kill(dav, signal.SIGTERM)
                until(lambda: read_pid("seafdav") not in (0, dav), "SeafDAV 没有重新启动", limit=25)
                until(lambda: dav_ready(dav_port), "SeafDAV 重启后没有返回 HTTP 认证要求")
                assert read_pid("seaf-server") == core and read_pid("fileserver") == fileserver
                assert "Running WsgiDAV" in (logs / "True.launch").read_text()
            assert not any(read_pid(name) for name in ("seafdav", "fileserver", "seaf-server", "controller"))
            until(lambda: listener_closed(dav_port), "停止 controller 后 SeafDAV 仍在监听")
            print("配置启用真实 SeafDAV，WebDAV 就绪、独立恢复、停止后清理 PID", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixtures", "c", "go-core", "go-fileserver", "controller"):
        parser.add_argument("--" + name, type=Path, required=True)
    parser.add_argument("--with-seafdav", action="store_true")
    args = parser.parse_args()
    run(*(path.resolve(strict=True) for path in (
        args.fixtures, args.c, args.go_core, args.go_fileserver, args.controller,
    )), with_seafdav=args.with_seafdav)


if __name__ == "__main__":
    main()
