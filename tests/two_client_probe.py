"""在隔离核心内启动两个独立的桌面客户端，通过本机代理同步。"""

from contextlib import closing, ExitStack
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import struct
import sys
import time

REPO = "d0e8d3ca-9855-4f51-a8dc-af711a6638d9"
ACTORS = ("owner", "reader")
OWNER, READER = ("owner@example.test", "reader@example.test")
ROOT = Path("/tmp/two-clients")
LEFT = b"offline left\n"
RIGHT = b"offline right\n"
A = b"first client changed the same file\n"
B = b"second client also changed it\n"
LIVE = b"pushed after reconnect\n"
DENIED = b"revoked\n"
C = b"C continued after handoff\n"


def device(actor):
    return sha1(("desktop-" + actor).encode()).hexdigest()


def manifest(files):
    return {name: sha256(body).hexdigest() for name, body in files.items()}


def tree(work):
    from live_notifications_probe import require
    paths = list(work.iterdir())
    require(all(p.is_file() and not p.is_symlink() for p in paths), "桌面出现额外目录或链接")
    return manifest({p.name: p.read_bytes() for p in paths})


def branches(root):
    path = root / "data/branch.db"
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        return dict(db.execute("SELECT name,commit_id FROM Branch WHERE repo_id=?", (REPO,)))


class Desktop:
    def __init__(self, stack, actor, token):
        from c_identity import listeners
        from live_notifications_probe import DESKTOP, HOST, executable, require
        from pysearpc import NamedPipeClient
        from seahub_probe import child
        from two_client_relay import Relay

        self.actor = actor
        self.root = ROOT / actor
        conf, data, work = (self.root / n for n in ("ccnet", "data", "work"))
        self.checkout = work / "personal"
        for path in (conf / "logs", data, self.checkout):
            path.mkdir(parents=True, exist_ok=True)
        config = conf / "ccnet.conf"
        if not config.exists():
            config.write_text("[General]\nID=" + device(actor) + "\nNAME=" + actor + "\n")
        pipe = data / "seafile.sock"
        if pipe.is_socket():
            pipe.unlink()
        env = {"HOME": str(self.root), "PATH": os.defpath, "LD_LIBRARY_PATH": "/opt/desktop/lib:/opt/seafile/lib"}
        self.proc = stack.enter_context(child([DESKTOP, "-c", conf, "-d", data, "-w", work], self.root, env))
        pid = self.proc.pid
        proc = Path("/proc") / str(pid)
        until = time.monotonic() + 45
        while not pipe.is_socket() or not listeners(proc, pipe, None):
            require(self.proc.poll() is None and time.monotonic() < until, "桌面 RPC 未就绪")
            time.sleep(.05)

        class Client(NamedPipeClient):
            def _create_transport(self):
                transport = super()._create_transport()
                transport.pipe.settimeout(10)
                cred = transport.pipe.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
                require(struct.unpack("=3i", cred)[0] == pid, "桌面 RPC 对端错误")
                return transport

        self.client = Client(str(pipe), "seafile-rpcserver")
        require(self.call("set_config", "client_name", actor) == 0
                and self.call("get_config", "client_id") == device(actor)
                and self.call("get_config", "client_name") == actor
                and "/libwebsockets.so.16" in (proc / "maps").read_text(), "设备配置或通知依赖不符")
        self.relay = stack.enter_context(closing(Relay(actor, device(actor), pid, token, 18081 + ACTORS.index(actor))))
        self.url = f"http://{HOST}:{self.relay.server_port}"
        self.info = {"pid": pid, "device": device(actor), "root": str(self.root), "port": self.relay.server_port,
                     "sha256": executable(pid, DESKTOP), "requests": self.relay.requests, "links": self.relay.links}

    def call(self, method, *args):
        from live_notifications_probe import require
        reply = json.loads(self.client.call_remote_func_sync(json.dumps(["seafile_" + method, *args])))
        require("ret" in reply, "桌面调用失败 " + method)
        return reply["ret"]

    def clone(self, token):
        from live_notifications_probe import require
        result = self.call("clone", REPO, 1, "personal", str(self.checkout), token, None, None,
                           self.actor + "@example.test", None, 0, json.dumps({"server_url": self.url}))
        require(result == REPO, "克隆任务不符")

    def synced(self, head, files):
        return (self.call("get_repo", REPO) and branches(self.root) == {"master": head, "local": head}
                and tree(self.checkout) == manifest(files))

    def sync(self):
        from live_notifications_probe import require
        require(self.call("sync", REPO, None) == 0, "手工同步失败")


def run(payload):
    from c_identity import listeners
    from live_notifications_probe import CORE, NOTIFY, URL, executable, file_id, notification_pid, require
    from read_rpc_matrix import CLIENT, client_for
    from seafdav_probe import PIPE, head
    from zip_tasks_probe import clocks, window

    pid, phase = payload["pid"], payload["phase"]
    require(phase in ("first", "handoff") and payload["backend"] in ("sqlite", "mysql")
            and os.environ["ENABLE_NOTIFICATION_SERVER"] == "true" and os.environ["INNER_NOTIFICATION_SERVER_URL"] == URL
            and re.fullmatch("[0-9a-f]{64}", os.environ["JWT_PRIVATE_KEY"])
            and listeners(Path("/proc") / str(pid), PIPE, CORE), "核心或临时通知配置不符")
    notify = notification_pid()
    client = client_for(pid)
    before = head(client)
    start = clocks()
    first = phase == "first"
    if first:
        require(client.check_permission(REPO, OWNER) == "rw" and client.check_permission(REPO, READER) == "r"
                and client.set_share_permission(REPO, OWNER, READER, "rw") == 0
                and client.check_permission(REPO, READER) == "rw", "分享授权不符")
        tokens = {actor: client.seafile_generate_repo_token(REPO, actor + "@example.test") for actor in ACTORS}
    else:
        tokens = {actor: client.seafile_list_repo_tokens_by_email(actor + "@example.test")[0].token for actor in ACTORS}
    require(len(set(tokens.values())) == 2 and all(re.fullmatch("[0-9a-f]{40}", t) for t in tokens.values()),
            "签发结果不符")
    issued = {a: sha256(t.encode()).hexdigest() for a, t in tokens.items()}
    events = []
    with ExitStack() as stack:
        clients = {actor: Desktop(stack, actor, tokens[actor]) for actor in ACTORS}
        left, right = clients.values()

        def wait(name, condition, timeout=35):
            end = time.monotonic() + timeout
            while True:
                for desk in clients.values():
                    require(desk.proc.poll() is None, "桌面提前退出")
                    require(not desk.relay.error, name + " " + str(desk.relay.error))
                if condition():
                    return
                require(time.monotonic() < end, name + " 超时")
                time.sleep(.1)

        def checkpoint(name):
            observed = {"name": name, "head": head(client), "trees": {a: tree(d.checkout) for a, d in clients.items()},
                        "branches": {a: branches(d.root) for a, d in clients.items()}}
            events.append(observed)
            if name in ("offline", "concurrent"):
                require(all(not d.relay.online.is_set() for d in clients.values()), "写入时客户端未断开")
            return observed["head"]

        if first:
            for actor, desk in clients.items():
                desk.clone(tokens[actor])
                wait("clone-" + actor, lambda: desk.synced(before, {}))
            wait("subscribe", lambda: all(d.relay.links and d.relay.links[-1]["subscriptions"]
                                          for d in clients.values()))
            checkpoint("clone")
            for d in clients.values():
                d.relay.online.clear()
            wait("disconnect", lambda: all(not d.relay.connected.is_set() for d in clients.values()))
            (left.checkout / "left.txt").write_bytes(LEFT)
            (right.checkout / "right.txt").write_bytes(RIGHT)
            checkpoint("offline")
            left.relay.online.set()
            left.sync()
            wait("publish-left", lambda: head(client) != before and left.synced(head(client), {"left.txt": LEFT}))
            one = checkpoint("publish-left")
            right.relay.online.set()
            right.sync()
            wait("publish-right", lambda: head(client) != one)
            left.sync()
            files = {"left.txt": LEFT, "right.txt": RIGHT}
            wait("merge", lambda: all(d.synced(head(client), files) for d in clients.values()))
            both = checkpoint("merge")
            for d in clients.values():
                d.relay.online.clear()
            wait("disconnect", lambda: all(not d.relay.connected.is_set() for d in clients.values()))
            (left.checkout / "left.txt").write_bytes(A)
            (right.checkout / "left.txt").write_bytes(B)
            checkpoint("concurrent")
            left.relay.online.set()
            left.sync()
            wait("update-left", lambda: head(client) != both and left.synced(head(client), {**files, "left.txt": A}))
            prior = checkpoint("update-left")
            right.relay.online.set()
            right.sync()
            wait("update-right", lambda: head(client) != prior)
            left.sync()
            wait("conflict", lambda: tree(left.checkout) == tree(right.checkout) and len(tree(left.checkout)) == 3
                 and all(branches(d.root) == {"local": head(client), "master": head(client)}
                         for d in clients.values()))
            conflict = checkpoint("conflict")
            wait("resubscribe", lambda: all(len(d.relay.links) == 2 and d.relay.links[-1]["subscriptions"] == 1
                                             for d in clients.values()), timeout=85)
            checkpoint("reconnected")
            (left.checkout / "live.txt").write_bytes(LIVE)
            left.sync()
            wait("live", lambda: head(client) != conflict and all(d.relay.links[-1]["updates"] == [head(client)]
                           and branches(d.root) == {"local": head(client), "master": head(client)}
                           for d in clients.values()) and tree(left.checkout) == tree(right.checkout))
            checkpoint("live")
            require(client.seafile_remove_share(REPO, OWNER, READER) == 0
                    and client.check_permission(REPO, READER) is None, "撤销分享失败")
            (right.checkout / "denied.txt").write_bytes(DENIED)
            right.sync()
            wait("deny", lambda: any(r[2:] == ["upload", 403] for r in right.relay.requests))
            checkpoint("deny")
        else:
            require(client.check_permission(REPO, OWNER) == "rw" and client.check_permission(REPO, READER) is None,
                    "接管后分享状态有误")
            wait("restored", lambda: all(d.call("get_repo", REPO) for d in clients.values()))
            wait("rejected", lambda: any(r[2:] == ["upload", 403] for r in right.relay.requests))
            wait("subscriptions", lambda: all(d.relay.links and d.relay.links[0]["subscriptions"]
                                              for d in clients.values()))
            require(client.seafile_get_commit(REPO, 1, before).id == before,
                    "接管时原版未读回最后提交")
            for path in left.checkout.iterdir():
                require(client.seafile_get_file_id_by_path(REPO, "/" + path.name) == file_id(path.read_bytes()),
                        "接管时原版按路径读取的文件不符")
            checkpoint("read-back")
            require(sum(row[2:] == ["upload", 403] for row in right.relay.requests) == 1,
                    "接管后首次拒绝记录不符")
            # 更新帧唤醒两个桌面。等读者自行重试并再次被拒绝，再验库主收到的完整文件。
            path = ROOT / "after.txt"
            path.write_bytes(C)
            require(client.seafile_post_file(REPO, str(path), "/", "after.txt", OWNER) == 0, "C 续写失败")
            wait("continue", lambda: head(client) != before
                 and all(d.relay.links[0]["updates"] == [head(client)] for d in clients.values())
                 and branches(left.root) == {"local": head(client), "master": head(client)}
                 and (left.checkout / "after.txt").is_file()
                 and sum(row[2:] == ["upload", 403] for row in right.relay.requests) == 2)
            checkpoint("continue")
        require(client.peer == pid and notification_pid() == notify
                and all(not d.relay.error and d.proc.poll() is None for d in clients.values()),
                "服务或通知进程变化")
        return {**payload, "before": before, "after": head(client), "peer_pid": client.peer,
                "window": window(start, clocks()), "events": events, "issued": issued,
                "python": ".".join(map(str, sys.version_info[:3])), "client": CLIENT,
                "client_sha256": sha256(Path(CLIENT).read_bytes()).hexdigest(),
                "notification_pid": notify, "notification_sha256": executable(notify, NOTIFY),
                "desktops": {a: d.info for a, d in clients.items()}}


if __name__ == "__main__":
    from live_notifications_probe import ProbeError
    try:
        print(json.dumps(run(json.load(sys.stdin)), sort_keys=True))
    except Exception as exc:
        import traceback
        trace = traceback.extract_tb(exc.__traceback__)
        line = next(frame.lineno for frame in reversed(trace) if frame.filename == __file__)
        reason = str(exc) if isinstance(exc, ProbeError) else type(exc).__name__
        sys.exit(f"双桌面第 {line} 行，{reason}")
