"""在已启动服务的 Linux 容器中由原版客户端核对进程和 Unix socket。"""

import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import sys
import time

from seafile import ServerThreadedRpcClient, rpcclient


class Client(ServerThreadedRpcClient):
    peer = None

    def _create_transport(self):
        transport = super()._create_transport()
        cred = transport.pipe.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
        self.peer = struct.unpack("3i", cred)[0]
        return transport


def identify(expected):
    pipe = Path(os.environ["SEAFILE_DATA_DIR"]) / "seafile.sock"
    pidfile = Path("/tmp/seaf/pid")
    deadline = time.monotonic() + 20
    while not (pipe.is_socket() and pidfile.is_file() and pidfile.stat().st_size):
        if time.monotonic() > deadline:
            raise TimeoutError("未出现本实例的 PID 文件和 seafile.sock")
        time.sleep(0.05)
    pid = int(pidfile.read_text())
    exe = Path("/proc") / str(pid) / "exe"
    sha = hashlib.sha256()
    with exe.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            sha.update(chunk)
    digest = sha.hexdigest()
    binary = os.readlink(exe)
    if binary != expected["binary"] or digest != expected["sha256"]:
        raise ValueError("运行中进程与候选产物不一致")
    if digest == Path("/opt/c/SHA256SUMS").read_text().split()[0]:
        raise ValueError("候选为锁定 C 二进制")
    if rpcclient.__file__ != expected["client"]:
        raise ValueError("未加载原版客户端")
    client = Client(str(pipe))
    if client.service_name != "seafserv-threaded-rpcserver":
        raise ValueError("服务名不符")
    count = client.seafile_count_repos()
    if client.peer != pid or type(count) is not int or count < 0:
        raise ValueError("socket 对端或库计数不符")
    return {
        "pid": pid, "binary": binary, "sha256": digest, "client": rpcclient.__file__,
        "socket": str(pipe), "service": client.service_name, "repo_count": count,
    }


if __name__ == "__main__":
    print(json.dumps(identify(json.load(sys.stdin))))
