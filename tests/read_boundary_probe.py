"""仅在锁定客户端容器中运行。响应原文和解码对象只在容器内比较。"""

from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import sqlite3
import sys
from uuid import UUID

if __package__:
    from . import read_boundary_fixture as fixture, read_rpc_matrix as rpc
else:
    import read_boundary_fixture as fixture
    import read_rpc_matrix as rpc


def seed(client):
    rid = client.seafile_create_repo("boundary-trash", "fixture", fixture.TRASH_OWNER, None, 2, None, None)
    rpc.require(rid and client.seafile_destroy_repo(rid) == 0, "原版创建回收站条目失败")
    rpc.require(client.get_trash_repo_owner(rid) == fixture.TRASH_OWNER, "造数后无法读出回收站条目")
    return {"trash": rid}


def read(client, name, request, expect=None):
    method = request[0]
    try:
        text, decoded = client.read(request)
        raw = json.loads(text)
        rpc.require(isinstance(raw, dict) and set(raw) in ({"ret"}, {"ret", "err_code", "err_msg"}),
                    "方法未注册或响应结构不符")
        if expect is not None:
            rpc.require(rpc.canonical(raw) == rpc.canonical(expect), "返回值或错误不符合固定预期")
        else:
            rpc.require(set(raw) == {"ret"} and raw["ret"] is not None, "正常回读未取得数据")
        rpc.require(rpc.canonical(decoded) == rpc.canonical(rpc.expected_decoded(method, raw)),
                    "原客户端解码不符")
        return raw["ret"], {
            "name": name, "method": method, "request": rpc.sha(rpc.canonical(request)),
            "raw": rpc.sha(text), "json": rpc.sha(rpc.canonical(raw)), "decoded": rpc.sha(rpc.canonical(decoded)),
            "err_code": raw.get("err_code"),
        }
    except Exception as exc:
        reason = str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__
        raise rpc.MatrixError(f"{name} {reason}") from None


def controls(client, ids):
    rows = []
    for name, request in fixture.controls(ids).items():
        value, row = read(client, name, request)
        if name in ("count", "storage", "files"):
            valid = type(value) is int and value > 0
        elif name == "default-id":
            valid = str(UUID(value)) == value
        elif name in ("all", "owned", "search", "orphan", "trash-list"):
            key = {"orphan": "encrypted", "trash-list": "trash"}.get(name, "plain")
            valid = any(item["repo-id"] == ids[key] for item in value)
        elif name == "trash-owner":
            valid = value == fixture.TRASH_OWNER
        elif name == "empty-file":
            valid = value == rpc.ZERO
        else:
            valid = value["repo-id"] == ids["virtual" if name == "virtual" else "plain"]
        rpc.require(valid, f"{name} 正常回读值不符")
        rows.append(row)
    return rows


@contextmanager
def sqlite_fault(backend, phase, ids):
    if backend == "mysql" or phase == "arguments":
        yield
        return
    data = Path(os.environ["SEAFILE_DATA_DIR"])
    rpc.require(backend == "sqlite" and data == Path("/tmp/seaf/seafile-data"), "需要隔离的 SQLite 副本")
    uri = (data / "seafile.db").as_uri() + "?mode=rw"
    with closing(sqlite3.connect(uri, uri=True, isolation_level=None)) as conn:
        with fixture.fault(conn.execute, phase, ids):
            yield


def run(payload):
    client = rpc.client_for(payload["pid"])
    phase, ids = payload["phase"], payload["ids"]
    if phase == "seed":
        return seed(client)
    if phase == "controls":
        rows = controls(client, ids)
        expected_calls = 2 * len(rows)
    else:
        steps = fixture.batches(ids)[phase]
        rows = []
        with sqlite_fault(payload["backend"], phase, ids):
            for name, request, expect in steps:
                _, row = read(client, name, request, expect)
                # 使用同一连接且不依赖被改名的表，确认错误后仍能处理下一条请求。
                _, row["followup"] = read(client, "followup", ["seafile_is_valid_filename", ids["plain"], "ok.txt"],
                                          {"ret": 1})
                rows.append(row)
        expected_calls = 4 * len(steps)
    rpc.require(client.peer == payload["pid"] and client.calls == expected_calls, "调用数或连接不符")
    return rows


if __name__ == "__main__":
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
    print(rpc.canonical(result))
