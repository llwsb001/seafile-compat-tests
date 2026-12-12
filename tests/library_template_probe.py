"""容器内只读模板输入，按实际 readdir 顺序采集路径字节及内容摘要。"""

import hashlib
import json
import os
from pathlib import Path
import sys


def walk(root, prefix=b""):
    with os.scandir(root) as stream:
        for entry in stream:
            name = prefix + entry.name
            if entry.is_dir(follow_symlinks=False):
                yield name.hex(), None
                yield from walk(entry.path, name + b"/")
            elif entry.is_file(follow_symlinks=False):
                with open(entry.path, "rb") as stream_file:
                    yield name.hex(), hashlib.sha256(stream_file.read()).hexdigest()
            else:
                raise ValueError("模板含非常规目录项")


def inspect(payload):
    folder = Path(os.environ["SEAFILE_DATA_DIR"]) / "library-template"
    result = list(walk(bytes(folder))) if folder.exists() else None
    if payload.get("finish") and result is not None:
        # macOS 无法接收带非法 UTF-8 名称的目录。只移走已经核对的合成输入，
        # 每个实例启动前都会重新放入同一份归档。数据库与存储由启动器停服导出。
        folder.rename("/tmp/verified-template")
    return result


if __name__ == "__main__":
    print(json.dumps(inspect(json.load(sys.stdin))))
