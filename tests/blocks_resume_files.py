"""容器内核实分片、扩展属性和原始块。停服后的临时文件在宿主再次核对。"""

import hashlib
import json
import os
from pathlib import Path
import re
import stat
import sys
from uuid import UUID

DATA = Path("/tmp/seaf/seafile-data")
SHARED = "cluster-shared"
ATTR = "user.seafile.file_mtime"


def require(ok, why):
    if not ok:
        raise ValueError(why)


def inventory(root):
    items = {}
    for path in root.rglob("*"):
        require(not path.is_symlink(), "临时目录出现符号链接")
        if path.is_dir():
            continue
        require(path.is_file(), "临时文件类型不符")
        data = path.read_bytes()
        items[path.relative_to(root).as_posix()] = {
            "size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
            "mode": stat.S_IMODE(path.stat().st_mode),
        }
    return items


def temporary(data, restored=None):
    """仅重建 docker cp 遗失的属性，先检查停服导出、导入的条目、权限和字节。"""
    root = data / "httptemp"
    require((root / SHARED).is_dir() and not inventory(data / "tmpfiles"), "共享目录缺失或遗留索引文件")
    items = inventory(root)
    if restored is not None:
        require(items == without_attributes(restored), "重启后分片名称、模式或内容不符")
    for key, item in items.items():
        path = root / key
        require(path.parent == root / SHARED, "未删除临时接收文件")
        attr = os.getxattr(path, ATTR).decode("ascii") if ATTR in os.listxattr(path) else None
        if restored is not None:
            saved = restored[key]["mtime"]
            if saved is not None and attr is None:
                os.setxattr(path, ATTR, saved.encode("ascii"), flags=os.XATTR_CREATE)
                attr = os.getxattr(path, ATTR).decode("ascii")
            require(attr == saved, "恢复后扩展属性不符")
        item["mtime"] = attr
    return items


def without_attributes(items):
    return {name: {k: v for k, v in info.items() if k != "mtime"} for name, info in items.items()}


def blocks(data, repo):
    require(str(UUID(repo)) == repo, "库 ID 异常")
    root = data / "storage/blocks" / repo
    found = {}
    for path in root.rglob("*"):
        require(not path.is_symlink(), "块目录出现符号链接")
        if path.is_dir():
            continue
        key = path.relative_to(root).as_posix()
        require(re.fullmatch("[0-9a-f]{2}/[0-9a-f]{38}", key) and path.is_file(), "块路径或类型不符")
        content = path.read_bytes()
        oid = hashlib.sha1(content).hexdigest()
        require(key == oid[:2] + "/" + oid[2:], "原始块内容与其路径不符")
        found[oid] = hashlib.sha256(content).hexdigest()
    return found


if __name__ == "__main__":
    payload = json.load(sys.stdin)
    print(json.dumps({"temp": temporary(DATA, payload.get("restore")), "blocks": blocks(DATA, payload["repo"])}))
