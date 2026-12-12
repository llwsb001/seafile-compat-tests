"""单次导入，核对 Searpc 对端、原版解码、来源文件和本次新增对象。"""

import json
import os
from pathlib import Path
import sys
import time

import empty_paths_probe as paths
import first_file_probe as rpc
from read_rpc_matrix import MatrixError, canonical, client_for, require, sha


def invoke(client, request):
    if request[0] == "seafile_post_multi_files":
        require(not hasattr(client, request[0]), "原版客户端不应提供批量导入包装")
        return client.call_remote_func_sync(json.dumps(request)), None
    require(request[0] == "seafile_put_file", "未知的导入方法")
    text, _, typed = rpc.cc.call(client, request)
    return text, typed


def sources(root):
    return {p.name: paths.identity.digest(p) for p in root.iterdir()}


def scratch():
    root = Path(os.environ["SEAFILE_DATA_DIR"]) / "tmpfiles"
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def run(payload):
    client = client_for(payload["pid"])
    request = payload["request"]
    # 在每个容器中使用同一组路径，实际文件与缺失输入都属于本次请求。
    root = Path("/tmp/file-import")
    root.mkdir(exist_ok=True)
    require(not sources(root), "上次调用遗留了来源文件")
    for i, content in enumerate(payload["inputs"]):
        if content is not None:
            with (root / str(i)).open("xb") as stream:
                stream.write(bytes.fromhex(content))
    before, staging, temporary = paths.objects(), sources(root), scratch()
    begin = int(time.time())
    text, typed = invoke(client, request)
    end = int(time.time())
    require(client.calls == 1 and client.peer == payload["pid"] and canonical(client.request) == canonical(request),
            "实际请求、调用次数或 socket 对端不符")
    after = paths.objects()
    require(before.items() <= after.items(), "旧对象被删除或替换")
    require(staging == sources(root) and temporary == scratch(), "来源文件被更改或服务残留临时文件")
    # 先校验对象和来源，减少 SQLite 只读事务与原版后台统计 COMMIT 争锁。
    # 仍在同次探针、下一次 RPC 前读取一致快照，不重发写入。
    rows = None
    if payload.get("queries"):
        time.sleep(0.01)
        rows = rpc.sqlite_rows(payload["queries"])
    for name in staging:
        (root / name).unlink()
    return {"request": sha(canonical(client.request)), "text": text, "typed": typed, "window": [begin, end],
            "sources": staging, "rows": rows, "added": sorted(after.keys() - before.keys())}


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
