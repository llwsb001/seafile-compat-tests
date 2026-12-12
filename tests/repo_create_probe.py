"""在客户端容器内核对实际运行的程序，单次 RPC 同时保留响应原文和解码。"""

import hashlib
import json
import os
from pathlib import Path
import sys

import first_file_probe as rpc
from read_rpc_matrix import CLIENT, MatrixError, canonical, require


def digest(path):
    checksum = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            checksum.update(chunk)
    return checksum.hexdigest()


def run(payload):
    exe = Path("/proc") / str(payload["pid"]) / "exe"
    config = Path(os.environ["SEAFILE_CENTRAL_CONF_DIR"]) / "seafile.conf"
    require(os.readlink(exe) == payload["binary"] and digest(exe) == payload["sha256"],
            "实际服务程序与工厂声明不符")
    require(digest(Path(CLIENT)) == payload["client_sha256"], "原版客户端摘要不符")
    require(config.read_text() == payload["config"], "服务配置不符")
    return rpc.run({"pid": payload["pid"], "requests": payload["requests"], "queries": payload["queries"]})


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
