"""在同步冲突发布期间，观察真实回环 Seahub 对修改者昵称的查询。"""

import hashlib
import json
import os
from pathlib import Path
import select
import subprocess
import sys

OWNER = "owner@example.test"
NICKNAME = "林 青"
ROUTE = "/api/v2.1/internal/user-list/"
LOG = "nickname.jsonl"
CLIENT = "/opt/c-src/python/seafile/rpcclient.py"
CLIENT_SHA256 = "a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52"
PROBE = Path(__file__).resolve()
EXPECTED = {"method": "POST", "status": 200, "actor": "owner", "name_matches": True}


def require(ok, message):
    if not ok:
        raise ValueError(message)


def configure(settings):
    """迁移后只往本次独占的 Seahub 数据库写一份合成资料。"""
    from seahub.profile.models import Profile

    Profile.objects.add_or_update(OWNER, nickname=NICKNAME)
    require(Profile.objects.get(user=OWNER).nickname == NICKNAME, "昵称资料落库不符")
    settings.MIDDLEWARE = ["conflict_nickname_probe.observe", *settings.MIDDLEWARE]


def observe(get_response):
    """Django 最外层中间件，原样交还真实视图的响应，日志不含正文或请求头。"""
    def middleware(request):
        if request.path != ROUTE:
            return get_response(request)
        # Django 会缓存 body，后续原版 DRF 视图仍能正常解析。
        body = request.body
        response = get_response(request)
        try:
            owner = (request.META["REMOTE_ADDR"] == "127.0.0.1" and not request.META["QUERY_STRING"]
                     and json.loads(body) == {"user_id_list": [OWNER]})
            user, = json.loads(response.content)["user_list"]
            matched = user["email"] == OWNER and user["name"] == NICKNAME
        except (ValueError, KeyError, TypeError):
            owner = matched = False
        entry = {"method": "POST" if request.method == "POST" else "other", "status": response.status_code,
                 "actor": "owner" if owner else "other", "name_matches": matched}
        with Path(LOG).open("a") as stream:
            print(json.dumps(entry), file=stream)
        return response

    return middleware


def check_identity(identity, pid, backend):
    fixed = {"pid": pid, "peer_pid": pid, "backend": backend, "client": CLIENT,
             "client_sha256": CLIENT_SHA256, "python": "3.12.12"}
    require(isinstance(identity, dict) and identity.keys() == fixed.keys() | {"hub_pid", "redis_pid"}
            and all(identity[k] == v for k, v in fixed.items()), "核心、后端或原版 Python 客户端不符")
    pids = [identity[k] for k in ("pid", "peer_pid", "hub_pid", "redis_pid")]
    require(all(type(p) is int and p > 0 for p in pids) and len(set(pids)) == 3, "进程归属不符")


def check_callbacks(entries):
    require(isinstance(entries, list) and len(entries) == 1, "Seahub 昵称回调次数不符")
    entry, = entries
    require(entry == EXPECTED and entry["name_matches"] is True and type(entry["status"]) is int,
            "Seahub 昵称查询或响应不符")
    return {"calls": len(entries), **entry}


def read_report(raw):
    try:
        return json.loads(raw)
    except ValueError:
        raise ValueError("昵称探针未返回有效报告") from None


def capture(pid, backend):
    """容器内只经标准输入等待业务回放结束，探针不主动调用用户查询接口。"""
    from c_identity import listeners
    import seahub_probe as hub

    require(os.environ["SITE_ROOT"] == "/" and listeners(Path("/proc") / str(pid),
            Path(hub.DATA) / "seafile.sock", 8082), "站点、回环地址或监听进程不符")
    with hub.session(pid, backend, script=__file__) as (identity, database):
        identity["client_sha256"] = hashlib.sha256(Path(hub.CLIENT).read_bytes()).hexdigest()
        check_identity(identity, pid, backend)
        log = database.parent / LOG
        require(not log.exists(), "回放前已有昵称回调")
        print(json.dumps(identity), flush=True)
        require(select.select([sys.stdin], [], [], 300)[0] and sys.stdin.readline() == "finish\n",
                "昵称回放中止或超时")
        entries = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
        check_callbacks(entries)
    print(json.dumps(entries), flush=True)


class Capture:
    """主机端在独立的 docker exec 中运行，避免占用同步回放的 runner.py。"""

    def __init__(self, api, server, backend):
        self.api, self.server, self.backend = api, server, backend
        self.process = self.result = None

    def start(self):
        pid = self.server.evidence["pid"]
        container = self.server.container_id
        require(self.process is None and self.result is None and container and type(pid) is int and pid > 0
                and self.backend in ("sqlite", "mysql"), "昵称探针实例参数不符")
        for script in (PROBE, PROBE.with_name("seahub_probe.py"), PROBE.with_name("read_rpc_matrix.py"),
                       Path(self.api.__file__).with_name("c_identity.py")):
            self.api.docker("cp", script, f"{container}:/tmp/{script.name}")
        command = ["docker", "exec", "-i", container, "uv", "run", "--offline", "--no-project",
                   "--python", "/opt/consumer/venv/bin/python", "python", "-B", "/tmp/" + PROBE.name,
                   "--capture", str(pid), self.backend]
        proc = self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                               stderr=subprocess.DEVNULL)
        try:
            require(select.select([proc.stdout], [], [], 120)[0], "Seahub 启动超时")
            self.identity = read_report(proc.stdout.readline())
            check_identity(self.identity, pid, self.backend)
            return dict(self.identity)
        except BaseException:
            self._close()
            raise

    def _close(self, command=b""):
        proc, self.process = self.process, None
        try:
            output, _ = proc.communicate(command, timeout=20)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.communicate()
            raise TimeoutError("Seahub 昵称探针未退出") from None
        if command:
            require(proc.returncode == 0, "Seahub 昵称回调、进程或缓存校验失败")
            return read_report(output)

    def finish(self):
        require(self.process is not None, "昵称探针未启动")
        callbacks = check_callbacks(self._close(b"finish\n"))
        self.result = {**self.identity, **callbacks}
        return self.result

    def __enter__(self):
        self.start()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        if self.process is not None:
            if exc_type is None:
                self.finish()
            else:
                self._close()


if __name__ == "__main__":
    import seahub_probe as hub

    try:
        if len(sys.argv) == 3 and sys.argv[1] == "--serve":
            hub.serve(int(sys.argv[2]), setup=configure)
        else:
            require(len(sys.argv) == 4 and sys.argv[1] == "--capture", "入口参数不符")
            capture(int(sys.argv[2]), sys.argv[3])
    except Exception as exc:
        sys.exit(type(exc).__name__)
