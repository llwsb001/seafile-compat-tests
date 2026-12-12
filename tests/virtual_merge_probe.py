"""在一次写入收敛之后、下一次 RPC 之前，检查旧对象并导出本次新增对象。"""

import hashlib
import json
import os
from pathlib import Path
import sys
import time

from read_rpc_matrix import canonical, require


def changes(previous):
    root = Path(os.environ["SEAFILE_DATA_DIR"]) / "storage"
    files, added = {}, {}
    for path in root.rglob("*"):
        if path.is_file():
            key = path.relative_to(root).as_posix()
            data = path.read_bytes()
            files[key] = hashlib.sha256(data).hexdigest()
            if key not in previous:
                added[key] = data.hex()
    require(previous.items() <= files.items(), "旧对象被删除或覆盖")
    return {"added": added, "time": int(time.time())}


if __name__ == "__main__":
    print(canonical(changes(json.load(sys.stdin))))
