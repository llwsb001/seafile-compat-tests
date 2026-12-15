"""只在本次隔离容器内执行 v9 的同机负载与接管。"""

from contextlib import closing, ExitStack
import fcntl
from hashlib import sha256, shake_256
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import sqlite3
import struct
import sys
from threading import Event, Thread
import time
from urllib.parse import urlencode, urlsplit

from c_identity import listeners
import seahub_probe as hub
from live_notifications_probe import CORE, NOTIFY, executable, file_id, notification_pid
from read_rpc_matrix import client_for
from seafdav_probe import PIPE, head
from two_client_probe import ACTORS, Desktop, OWNER, READER, REPO, manifest

require = hub.require
WEB = "2526f1ca-635b-4eb4-baf3-0db7fc20ff77"
VIEW = "daa1e795-8e28-439a-956c-ee6eb953ae57"
MIB = 1 << 20


def transfer(repo, auth, name, data, *, upload):
    # 使用 Seahub 实际返回的链接。即使配置意外改变也不离开本副本的回环端口。
    base = f"/api2/repos/{repo}/"
    body, headers = None, {}
    if upload:
        suffix = "upload-link/?p=%2F"
        boundary = "seaf-load-fixture"
        headers["Content-Type"] = "multipart/form-data; boundary=" + boundary
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="parent_dir"\r\n\r\n/\r\n'
                f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{name}"\r\n'
                'Content-Type: application/octet-stream\r\n\r\n').encode()
        body += data + f"\r\n--{boundary}--\r\n".encode()
    else:
        suffix = "file/?" + urlencode({"p": "/" + name})
    code, link, *_ = hub.request(base + suffix, token=auth)
    require(code == 200 and isinstance(link, str), f"Seahub 链接返回 {code}")
    url = urlsplit(link)
    require(url.scheme == "http" and url.hostname == hub.HOST and url.port == CORE
            and url.username is None and not url.fragment and not url.query, "链接未指向本次核心")
    start = time.perf_counter()
    with closing(HTTPConnection(hub.HOST, CORE, timeout=60)) as conn:
        conn.request("POST" if upload else "GET", url.path + ("?ret-json=1" if upload else ""), body, headers)
        with conn.getresponse() as reply:
            require(reply.status == 200, f"文件传输返回 {reply.status}")
            response = reply.read()
    elapsed = time.perf_counter() - start
    if upload:
        item, = json.loads(response)
        require(item["name"] == name and item["size"] == len(data), "上传结果不符")
    else:
        require(sha256(response).digest() == sha256(data).digest(), "下载摘要不符")
    return elapsed


def denied(guest):
    require(hub.request(f"/api2/repos/{WEB}/", token=guest)[0] == 403, "无权限用户未被拒绝")
    with closing(HTTPConnection(hub.HOST, CORE, timeout=10)) as conn:
        conn.request("GET", f"/repo/{REPO}/commit/HEAD", headers={"Seafile-Repo-Token": "no-access-fixture-token"})
        with conn.getresponse() as reply:
            require(reply.status == 403, "无效同步令牌未被拒绝")
            reply.read()


def rss(pid, field="VmRSS"):
    lines = (Path("/proc") / str(pid) / "status").read_text().splitlines()
    return int(next(row.split()[1] for row in lines if row.startswith(field + ":"))) / 1024


def writer(path, offset, length):
    # 同 v9，只查询冲突的写锁，不对被测实例加锁。
    fmt = struct.Struct("@hhqqi4x")
    query = fmt.pack(fcntl.F_RDLCK, os.SEEK_SET, offset, length, 0)
    try:
        with path.open("rb") as stream:
            return fmt.unpack(fcntl.fcntl(stream, fcntl.F_GETLK, query))[0] == fcntl.F_WRLCK
    except FileNotFoundError:
        return False


def observe(start, pids, *, lock):
    sample = dict(seconds=time.perf_counter() - start, rss_mib={k: rss(pid) for k, pid in pids.items()})
    if lock:
        path = Path(hub.DATA) / "seafile.db"
        require(path.is_file(), "未找到 SQLite 主库")
        begin = time.perf_counter()
        sample["busy"] = False
        while writer(path, 0x40000000, 2) or writer(path.with_suffix(".db-shm"), 120, 1):
            if time.perf_counter() - begin >= .25:
                sample["busy"] = True
                break
            time.sleep(.005)
        sample["lock_ms"] = (time.perf_counter() - begin) * 1000
    return sample


def monitor(start, pids, backend, stop, samples, errors):
    try:
        lock_at = start
        while not stop.is_set():
            now = time.perf_counter()
            lock = backend == "sqlite" and now >= lock_at
            if lock:
                lock_at = now + .5
            samples.append(observe(start, pids, lock=lock))
            stop.wait(.05)
    except Exception as error:
        errors.append(type(error).__name__)


def contents(index, count):
    return {f"sync-{index}-{k}.bin": shake_256(f"sync-{index}-{k}.bin".encode()).digest(4096)
            for k in range(count)}


def projected(index):
    return f"projected-{index}.txt", f"round {index}".encode()


def mapping_db(backend):
    if backend == "sqlite":
        path = Path(hub.DATA) / "seafile.db"
        return sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    import MySQLdb
    require(backend == "mysql" and os.environ["SEAFILE_MYSQL_DB_HOST"] == "127.0.0.1"
            and os.environ["SEAFILE_MYSQL_DB_PORT"] == "3306", "数据库不在隔离回环内")
    return MySQLdb.connect(host="127.0.0.1", port=3306, autocommit=True,
                           user=os.environ["SEAFILE_MYSQL_DB_USER"],
                           passwd=os.environ["SEAFILE_MYSQL_DB_PASSWORD"],
                           db=os.environ["SEAFILE_MYSQL_DB_SEAFILE_DB_NAME"])


def projection(db):
    # 同一条只读语句观察原库分支和投影基准，不从两个时刻拼出相等的结果。
    with closing(db.cursor()) as cursor:
        cursor.execute(f"""SELECT b.commit_id, v.base_commit FROM VirtualRepo v
                           JOIN Branch b ON b.repo_id = v.origin_repo AND b.name = 'master'
                           WHERE v.repo_id = '{VIEW}' AND v.origin_repo = '{hub.ORIGIN}'""")
        (origin, base), = cursor.fetchall()
        require(isinstance(origin, str) and len(origin) == 40, "虚拟库原分支不符")
        return dict(origin=origin, base=base)


def run(payload):
    pid, backend, prior = payload["pid"], payload["backend"], payload["before"]
    profile = payload["profile"]
    count = profile["files"]
    proc = Path("/proc") / str(pid)
    require(listeners(proc, PIPE, CORE), "核心未同时监听原版 socket 和回环 HTTP 端口")
    notify = notification_pid()
    rpc = client_for(pid)
    before = head(rpc)
    require(rpc.peer == pid and rpc.check_permission(WEB, OWNER) == "rw"
            and rpc.check_permission(VIEW, OWNER) == "rw", "负载库身份或权限不符")
    if prior is None:
        require(rpc.check_permission(REPO, READER) == "r"
                and rpc.set_share_permission(REPO, OWNER, READER, "rw") == 0, "无法准备共享库")
        tokens = {actor: rpc.seafile_generate_repo_token(REPO, actor + "@example.test") for actor in ACTORS}
    else:
        require(before == prior["head"], "接管起点不符")
        tokens = {actor: next(x.token for x in rpc.seafile_list_repo_tokens_by_email(actor + "@example.test")
                              if x.repo_id == REPO) for actor in ACTORS}
    require(len(set(tokens.values())) == 2 and rpc.check_permission(REPO, READER) == "rw", "双机授权不符")
    observer = f'FILE_SERVER_ROOT = "http://{hub.HOST}:{CORE}"\n'
    with ExitStack() as stack:
        db = stack.enter_context(closing(mapping_db(backend)))
        service, _ = stack.enter_context(hub.session(pid, backend, observer=observer))
        auth = {}
        for actor in ("owner", "guest"):
            hub.login(actor, auth)
        desks = {actor: Desktop(stack, actor, tokens[actor]) for actor in ACTORS}
        pids = {"core": pid, "hub": service["hub_pid"], "redis": service["redis_pid"], "notify": notify,
                **{a: d.proc.pid for a, d in desks.items()}}
        require(len(set(pids.values())) == len(pids), "核心或消费者复用进程")
        expected, virtual = {}, {}

        def wait(label, predicate):
            end = time.monotonic() + 90
            while True:
                require(all(not d.relay.error and d.proc.poll() is None for d in desks.values()), label + " 客户端异常")
                if predicate():
                    return
                require(time.monotonic() < end, label + " 超时")
                time.sleep(.05)

        def settle(old):
            def ready():
                current = head(rpc)
                return (current != old and all(d.synced(current, expected) for d in desks.values())
                        and rpc.server_repo_size(REPO) == sum(map(len, expected.values())))
            wait("双机收敛", ready)
            return head(rpc)

        if prior is None:
            for actor, desk in desks.items():
                desk.clone(tokens[actor])
                wait("初始克隆", lambda: desk.synced(before, {}))
        else:
            for index in range(-1, prior["cycles"]):
                expected.update(contents(index, count))
                name, data = projected(index)
                virtual[name] = data
            del expected["sync--1-0.bin"]
            require(manifest(expected) == prior["files"] and manifest(virtual) == prior["virtual"], "接管清单不符")
            settle(None)
            for name, data in expected.items():
                require(rpc.get_file_id_by_path(REPO, "/" + name) == file_id(data), "原版未读回桌面文件")
            for name, data in virtual.items():
                require(rpc.get_file_id_by_path(hub.ORIGIN, "/docs/" + name) == file_id(data), "原库缺少投影")
                transfer(VIEW, auth["owner"], name, data, upload=False)
        wait("双机订阅", lambda: all(d.relay.links and d.relay.links[-1]["subscriptions"] for d in desks.values()))

        def cycle(index):
            name = f"web-{index}.bin"
            body = shake_256(f"sqlite-release-load-{name}".encode()).digest(profile["mib"] * MIB)
            up = transfer(WEB, auth["owner"], name, body, upload=True)
            down = transfer(WEB, auth["owner"], name, body, upload=False)
            require(rpc.del_file(WEB, "/", json.dumps([name]), OWNER) == 0
                    and rpc.get_file_id_by_path(WEB, "/" + name) is None, "网页文件未删除")
            batch = contents(index, count)
            old = head(rpc)
            start = time.perf_counter()
            for number, (filename, data) in enumerate(batch.items()):
                (desks[ACTORS[number % 2]].checkout / filename).write_bytes(data)
            expected.update(batch)
            current = settle(old)
            sync = time.perf_counter() - start
            title, content = projected(index)
            virtual[title] = content
            start = time.perf_counter()
            transfer(VIEW, auth["owner"], title, content, upload=True)
            oid = file_id(content)
            require(rpc.get_file_id_by_path(VIEW, "/" + title) == oid, "虚拟库文件 ID 不符")
            mapped = {}
            first_seen = stable_since = None

            def converged():
                nonlocal first_seen, stable_since
                if rpc.get_file_id_by_path(hub.ORIGIN, "/docs/" + title) != oid:
                    stable_since = None
                    return False
                now = time.perf_counter()
                if first_seen is None:
                    first_seen = now
                # 原库分支先于映射基准发布。连续两次在原路径读到新文件后才从
                # 进程外读表，避免在刚切分支时与 SQLite 的后续写入抢锁。
                if stable_since is None:
                    stable_since = now
                    return False
                if now - stable_since < .05:
                    return False
                mapped.update(projection(db))
                return mapped["origin"] == mapped["base"]

            try:
                wait("投影收敛", converged)
            except hub.ProbeError as exc:
                stage = "映射未对齐" if mapped else "文件未稳定可见"
                raise hub.ProbeError(f"{exc}，循环 {index}，{stage}") from exc
            delay = time.perf_counter() - start
            transfer(hub.ORIGIN, auth["owner"], "docs/" + title, content, upload=False)
            denied(auth["guest"])
            return dict(web_upload_ms=1000 * up, web_download_ms=1000 * down,
                        web_upload_mib_per_s=profile["mib"] / up, web_download_mib_per_s=profile["mib"] / down,
                        sync_batch_ms=1000 * sync, sync_batch_mib_per_s=count * 4096 / MIB / sync,
                        virtual_visible_ms=1000 * (first_seen - start),
                        virtual_convergence_ms=1000 * delay, web_sha256=sha256(body).hexdigest(),
                        sync_sha256=sha256(json.dumps(manifest(batch), sort_keys=True).encode()).hexdigest(),
                        head=current, file_id=oid, mapping=mapped)

        cycles, observations, errors = [], [], []
        elapsed = 0
        if prior is None:
            warmup = cycle(-1)
            stop = Event()
            start = time.perf_counter()
            monitor_thread = Thread(target=monitor, args=(start, pids, backend, stop, observations, errors))
            monitor_thread.start()
            try:
                while len(cycles) < profile["cycles"] or time.perf_counter() - start < profile["seconds"]:
                    cycles.append(cycle(len(cycles)))
                elapsed = time.perf_counter() - start
            finally:
                stop.set()
                monitor_thread.join()
            require(observations and not errors, "采样未完成")
            old = head(rpc)
            removed = "sync--1-0.bin"
            (desks["owner"].checkout / removed).unlink()
            del expected[removed]
            settle(old)
            require(rpc.get_file_id_by_path(REPO, "/" + removed) is None, "同步删除未生效")
        else:
            warmup = None
            denied(auth["guest"])
            require(rpc.get_file_id_by_path(REPO, "/sync--1-0.bin") is None, "接管后已删除文件复现")
            for index in range(-1, prior["cycles"]):
                require(rpc.get_file_id_by_path(WEB, f"/web-{index}.bin") is None, "接管后网页文件复现")
            expected["after.txt"] = b"written after takeover\n"
            (desks["reader"].checkout / "after.txt").write_bytes(expected["after.txt"])
            settle(before)
        require(all(not d.relay.error and d.proc.poll() is None for d in desks.values())
                and notification_pid() == notify, "核心消费者异常退出")
        # 即使同步树已经一致，也要核对两个方向最终可以从服务端读到投影。
        for title, content in virtual.items():
            require(rpc.get_file_id_by_path(VIEW, "/" + title) == file_id(content)
                    and rpc.get_file_id_by_path(hub.ORIGIN, "/docs/" + title) == file_id(content), "投影终态不符")
        mapped = projection(db)
        require(mapped["origin"] == mapped["base"], "虚拟库基准已偏离原库")
        require(listeners(proc, PIPE, CORE), "负载结束时核心监听已改变")
        return dict(listeners=dict(pid=pid, socket=PIPE, http=f"{hub.HOST}:{CORE}", before=True, after=True),
                    before=before, head=head(rpc), files=manifest(expected), virtual=manifest(virtual),
                    mapping=mapped, hwm_mib={name: rss(pid, "VmHWM") for name, pid in pids.items()},
                    wall_seconds=elapsed, samples=cycles, observations=observations, warmup=warmup,
                    hub=service, pids=pids, desktops={a: d.info for a, d in desks.items()},
                    notification_sha256=executable(notify, NOTIFY), client_sha256=sha256(Path(hub.CLIENT).read_bytes()).hexdigest(),
                    system=system())


def system():
    cgroup = Path("/sys/fs/cgroup")
    limits = {name: (cgroup / name).read_text().strip() for name in ("cpu.max", "memory.max")
              if (cgroup / name).is_file()}
    stat = os.statvfs(hub.DATA)
    return dict(cpu=os.cpu_count(), affinity=sorted(os.sched_getaffinity(0)), arch=os.uname().machine,
                block_size=stat.f_bsize, total_bytes=stat.f_blocks * stat.f_frsize, limits=limits,
                filesystem=next(line.split()[2] for line in Path("/proc/mounts").read_text().splitlines()
                                if line.split()[1] == "/"))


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
        reason = str(exc) if isinstance(exc, hub.ProbeError) else type(exc).__name__
        sys.exit(f"负载步骤 {' / '.join(trace)}，{reason}")
