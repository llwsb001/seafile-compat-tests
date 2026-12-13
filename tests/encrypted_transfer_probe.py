"""跨加密边界的增量检查。仅返回摘要、目录原文和新提交的根 ID。"""

import json
import os
from pathlib import Path
import sys
import time

from encrypted_files_probe import changes
from read_rpc_matrix import MatrixError, canonical

if __name__ == "__main__":
    try:
        root = Path(os.environ["SEAFILE_DATA_DIR"]) / "storage"
        added = changes(root, json.load(sys.stdin))
        print(canonical(dict(added=added, time=int(time.time()))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
