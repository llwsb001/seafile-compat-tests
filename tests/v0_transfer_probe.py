"""在隔离容器内检查旧对象，v0 新对象只导出原始字节摘要。"""

import json
import os
from pathlib import Path
import sys
import time
import zlib

from read_rpc_matrix import MatrixError, canonical, require
from repo_create_probe import digest


def changes(root, previous, legacy):
    added, seen = {}, {}
    for file in root.rglob("*"):
        if not file.is_file():
            continue
        key = file.relative_to(root).as_posix()
        seen[key] = digest(file)
        if key in previous:
            continue
        item = added[key] = {"sha256": seen[key]}
        kind, rid, _, _ = key.split("/")
        if kind == "fs" and rid not in legacy:
            item["fs"] = zlib.decompress(file.read_bytes()).decode()
        if kind == "commits":
            item["root"] = json.loads(file.read_bytes())["root_id"]
    require(previous.items() <= seen.items(), "旧对象被覆盖或删除")
    return {"added": added, "time": int(time.time())}


if __name__ == "__main__":
    try:
        root = Path(os.environ["SEAFILE_DATA_DIR"]) / "storage"
        print(canonical(changes(root, **json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
