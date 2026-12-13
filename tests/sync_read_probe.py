"""隔离网络中的同步读取回放。仅返回校验后的摘要、时间窗和一次性签发中继。"""

from contextlib import closing
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time

from ccnet_probe import call
import read_rpc_matrix as rpc
from read_rpc_matrix import canonical, require, sha
import sync_access_probe as access
from sync_read_http import exchange
from zip_tasks_probe import clocks, digest_case, normalize_event, wait_for, window


def notification_environment(enabled):
    flag = os.environ.get("ENABLE_NOTIFICATION_SERVER", "false")
    require(flag == ("true" if enabled else "false"), "隔离通知开关不符")
    if enabled:
        require(os.environ.get("INNER_NOTIFICATION_SERVER_URL") == "http://127.0.0.1:1"
                and re.fullmatch("[0-9a-f]{64}", os.environ.get("JWT_PRIVATE_KEY", "")), "通知测试环境不符")


def restore(symbols, previous):
    for name, prior in previous.items():
        value = access.mask(bytes.fromhex(prior["encoded"]), prior["mask"]).decode()
        require(name not in symbols and re.fullmatch("[0-9a-f]{40}", value)
                and sha(value) == prior["sha256"] and value not in symbols.values(), "上次签发值身份不符")
        symbols[name] = value


def stats(client, step, pending, result):
    expected, record = pending
    request = step["rpc"]
    require(request == ["pop_event", "seaf_server.stats"], "读取块后未取统计事件")
    deadline = time.monotonic() + 5
    while True:
        response = call(client, request)
        value = response[1]["ret"]
        if value is not None:
            break
        require(response[1] == {"ret": None} and time.monotonic() < deadline, "缺少块下载统计")
        result["polls"].setdefault(step["name"], []).append(digest_case(request, *response))
        time.sleep(.02)
    record.update(event_ctime=value["ctime"], event_end=clocks())
    record["event_window"] = window(record["clocks"][0], record["event_end"])
    normalized = normalize_event(response, expected, record["event_window"], expected["repo_id"])
    return {**digest_case(request, *normalized), "result": expected["msg_type"], "bytes": expected["bytes"]}


def replay(client, payload, result):
    symbols = payload["symbols"]
    restore(symbols, payload["previous"])
    before = client.calls
    pending = None
    for step in payload["steps"]:
        name = step["name"]
        try:
            if "http" in step:
                require(pending is None, "上次事件未核对")
                case, record, event = exchange(step, payload)
                result["http"][name] = record
                if event:
                    pending = (event, record)
            else:
                if pending and "bytes" in pending[0]:
                    case = stats(client, step, pending, result)
                else:
                    require(not pending or step["rpc"] == ["pop_event", "seaf_server.event"], "权限事件顺序错误")
                    case = access.observe(client, step, symbols, result, payload["masks"], pending)
                pending = None
            result["cases"].append({**case, "name": name, "frozen": "history" in step})
        except Exception as exc:
            reason = str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__
            raise rpc.MatrixError(f"{name} {reason}") from None
    calls = len(result["cases"]) - len(result["http"]) + sum(map(len, result["polls"].values()))
    require(pending is None and client.calls - before == calls, "遗漏事件或 RPC 数量不符")


def run(payload):
    from c_identity import listeners

    pid = payload["pid"]
    data = Path(os.environ["SEAFILE_DATA_DIR"])
    wait_for(lambda: listeners(Path("/proc") / str(pid), data / "seafile.sock", 8082), "监听归属不符")
    notification_environment(payload["notification"])
    client = rpc.client_for(pid)
    result = {"client_sha256": access.web.identity(pid, payload["config"], None),
              "repo_count": client.seafile_count_repos(),
              "cases": [], "issued": {}, "http": {}, "relay": {}, "polls": {}}
    require(client.peer == pid and result["repo_count"] == payload["repo_count"], "进程或实际业务库数量不符")
    replay(client, payload, result)
    if queries := payload["queries"]:
        uri = (data / "seafile.db").as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.create_function("fingerprint", 1, lambda token: None if token is None else sha(token))
            result["rows"] = {name: conn.execute(sql).fetchall() for name, sql in queries.items()}
    return result


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
