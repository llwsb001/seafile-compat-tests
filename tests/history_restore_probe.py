"""在隔离容器内执行单次变更，先核对对象，再读取 SQLite 事务快照。"""

import json
import sys
import time

import empty_paths_probe as paths
from read_rpc_matrix import MatrixError, canonical, require


def run(payload):
    require(len(payload["requests"]) == 1, "每次只允许一条变更")
    # 保留写前和写后全部文件的摘要。原版的提交 ID 不含父 ID，不允许同名覆盖。
    result = paths.run({**payload, "queries": {}})
    if payload["queries"]:
        # 原版异步统计在提交 SQLite 事务时可能与只读探针争锁。
        # 与文件导入探针一致，首次采样等 10 毫秒，仍早于下一条 RPC。
        time.sleep(0.01)
        result["rows"] = paths.rpc.sqlite_rows(payload["queries"])
    return result


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
