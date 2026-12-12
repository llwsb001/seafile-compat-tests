"""仅在隔离 Linux 容器中运行，等待后台打开第二个源文件对象后才发送取消。"""

from contextlib import contextmanager
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import time

from ccnet_probe import call
from read_rpc_matrix import canonical, client_for, require, sha


@contextmanager
def hold(path):
    # 不改写对象。写租约使另一个进程的 open 阻塞并给当前线程发送 SIGIO。
    blocked = {signal.SIGIO}
    previous = signal.pthread_sigmask(signal.SIG_BLOCK, blocked)
    # docker cp 可能保留宿主 UID。仅在当前隔离副本的租约期间使用探针 UID。
    owner = path.stat().st_uid
    try:
        if owner != os.geteuid():
            os.chown(path, os.geteuid(), -1)
        with path.open("r+b") as file:
            fcntl.fcntl(file, fcntl.F_SETLEASE, fcntl.F_WRLCK)
            try:
                yield
            finally:
                fcntl.fcntl(file, fcntl.F_SETLEASE, fcntl.F_UNLCK)
    finally:
        if owner != os.geteuid():
            os.chown(path, owner, -1)
        signal.pthread_sigmask(signal.SIG_SETMASK, previous)


def cancel(payload, path):
    client = client_for(payload["pid"])
    calls = []

    def invoke(request):
        start = int(time.time())
        text, raw, typed = call(client, request)
        calls.append(dict(request=sha(canonical(request)), text=text, typed=typed, window=[start, int(time.time())]))
        return raw["ret"]

    with hold(path):
        task = invoke(payload["request"])["task-id"]
        require(task and signal.sigtimedwait({signal.SIGIO}, 10), "未观察到打开第二个源文件，取消时序未验证")
        progress = invoke(["get_copy_task", task])
        require(progress and progress["done"] == 1 and progress["total"] == 2, "取消前进度不符")
        invoke(["cancel_copy_task", task])
        invoke(["cancel_copy_task", task])
    require(client.calls == len(calls) and client.peer == payload["pid"], "取消调用次数或连接对端不符")
    return {"calls": calls, "lease_break": True}


def main(payload):
    root = Path(os.environ["SEAFILE_DATA_DIR"]) / "storage"
    if "links" in payload:
        return [(root / left).samefile(root / right) for left, right in payload["links"]]
    return cancel(payload, root / payload["guard"])


if __name__ == "__main__":
    print(canonical(main(json.load(sys.stdin))))
