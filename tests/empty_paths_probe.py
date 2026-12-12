"""容器内单次写入。核对真实进程和客户端，并记录本次新增的对象路径。"""

import json
import os
from pathlib import Path
import sys

import first_file_probe as rpc
import repo_create_probe as identity
from read_rpc_matrix import MatrixError, canonical, require


def objects():
    storage = Path(os.environ["SEAFILE_DATA_DIR"]) / "storage"
    return {p.relative_to(storage).as_posix(): identity.digest(p) for p in storage.rglob("*") if p.is_file()}


def run(payload):
    if "identity" in payload:
        # 每个进程首次回读前核实一次原版客户端、实际二进制和服务配置。
        identity.run({**payload["identity"], "requests": [], "queries": {}})
        return {}
    require(len(payload["requests"]) == 1, "需要单次写请求")
    before = objects()
    result = rpc.run(payload)
    after = objects()
    require(before.items() <= after.items(), "旧对象被覆盖或删除")
    result["added"] = sorted(after.keys() - before.keys())
    return result


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
