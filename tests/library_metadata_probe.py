"""在原版客户端进程内安排两次同秒编辑，保留每次调用的独立时间窗口。"""

import json
import sys
import time

import repo_trash_probe
from read_rpc_matrix import MatrixError, canonical, require


def run(payload):
    batch = payload["batch"]
    require([item["request"][0] for item in batch] == [
        "seafile_edit_repo", "seafile_get_repo", "seafile_edit_repo", "seafile_get_repo",
    ], "碰撞请求次序不符")
    time.sleep(1.02 - time.time() % 1)
    calls = repo_trash_probe.run(payload)
    require(calls[0]["window"][0] == calls[2]["window"][1], "编辑跨秒，未验证碰撞")
    return calls


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
