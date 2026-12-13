"""在隔离服务进程上回放同步写入，逐请求核实 master、事件和统计，逐批核实落盘对象。"""

import json
import os
from pathlib import Path
import re
import sys

from ccnet_probe import call
import multipart_probe as form
import read_rpc_matrix as rpc
from read_rpc_matrix import canonical, require
import sync_access_probe as access
from sync_read_probe import restore
import sync_write_http as http
from sync_write_objects import merged_root
from zip_tasks_probe import digest_case, substitute, wait_for


def inventory(data, repo):
    storage = data / "storage"
    items = {}
    for kind in ("commits", "fs", "blocks"):
        root = storage / kind / repo
        require(not root.is_symlink(), "对象目录不能是符号链接")
        for path in root.rglob("*"):
            require(not path.is_symlink(), "存储对象不能是符号链接")
            if path.is_dir():
                continue
            require(path.is_file() and re.fullmatch("[0-9a-f]{2}/[0-9a-f]{38}", path.relative_to(root).as_posix()),
                    "存储对象路径或类型不符")
            items[path.relative_to(storage).as_posix()] = access.digest(path.read_bytes())
    return items


def event_plan(step, case, symbols, head):
    repo = symbols["repo"]
    if step.get("publish"):
        return {"event": {"msg_type": "repo-update", "repo_id": repo, "commit_id": head}}
    if case["route"] != "block" or case["status"] != 200 or step["name"] == "duplicate-left-block":
        return {}
    side = "left" if case["block"] == symbols["left_block_id"] else "right"
    require(case["block"] == symbols[side + "_block_id"], "块与统计标识不符")
    kind = "sync-file-upload" if case["method"] == "PUT" else "sync-file-download"
    return {"stats": {"msg_type": kind, "user_name": symbols["owner"],
                      "repo_id": repo, "bytes": symbols[side + "_size"]}}


def read_rpc(client, step, symbols, head):
    request = step["rpc"]
    args = substitute(request, symbols)
    require(head == symbols["merge"], "读回目录时 HEAD 不是已核实的合并提交")
    files = {e["name"]: e for e in merged_root(symbols)["dirents"]}
    response = call(client, args)
    raw = response[1]
    if args[0] == form.LIST:
        require(args[2:] == [head, "/"], "目录读回的提交或路径不符")
        form.check_directory(raw, files)
    else:
        require(args[0] == "seafile_get_file_id_by_path" and raw == {"ret": files[args[2].lstrip("/")]["id"]},
                "接管后按路径读取的文件标识不符")
    case = digest_case(request, *response)
    if "history" in step:
        case["historical_match"] = canonical(raw) == canonical(step["history"]["rpc"])
    return case


def observe_http(client, step, symbols, result):
    name, repo, prev = step["name"], symbols["repo"], result["head"]
    case, record = http.exchange(step, symbols, prev, result["merge_window"])
    head, branch = form.branch(client, repo)
    if step.get("publish") == "left":
        require(prev == symbols["base"] and head == symbols["left_commit_id"], "未从初始提交快进到左侧提交")
    elif step.get("publish") == "merge":
        require(prev == symbols["left_commit_id"] and head not in (prev, symbols["right_commit_id"], symbols["base"]),
                "旧分支发布未生成合并提交")
        record["merge"] = http.verify_merge(symbols, head, record["window"])
        symbols["merge"] = head
        result["merge_window"] = record["window"]
    else:
        require(head == prev, "非发布请求改变了 master")
    result["head"] = record["head"] = head
    record["branch"] = digest_case(["seafile_branch_gets", "$repo"], *branch)
    case.update(head="$merge" if head == symbols.get("merge") else head, branch=form.branch_case(branch))
    expected = event_plan(step, case, symbols, head)
    polls = []
    result["events"][name], case["events"] = form.events(client, expected, record["clocks"][0], polls)
    if polls:
        result["polls"][name] = polls
    result["http"][name] = record
    return case


def replay(client, payload, result):
    symbols = dict(payload["symbols"])
    restore(symbols, payload["previous"])
    before = client.calls
    head, _ = form.branch(client, symbols["repo"])
    require(head == payload["head"], "批次开始 master 与上次不符")
    result.update(cases=[], http={}, polls={}, events={}, issued={}, relay={}, head=head,
                  merge_window=payload["merge_window"])
    if result["merge_window"] is not None:
        http.verify_merge(symbols, head, result["merge_window"])
        symbols["merge"] = head
    else:
        require(head in (symbols["base"], symbols["left_commit_id"]), "批次开始出现未知提交")
    for step in payload["steps"]:
        name = step["name"]
        try:
            if "http" in step:
                case = observe_http(client, step, symbols, result)
            elif step["rpc"][0] == form.SYNC:
                case = access.observe(client, step, symbols, result, payload["masks"], None)
            else:
                case = read_rpc(client, step, symbols, result["head"])
            result["cases"].append({**case, "name": name, "frozen": "history" in step})
        except Exception as exc:
            reason = str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__
            raise rpc.MatrixError(f"{name} {reason}") from None
    # 开始查分支一次，每条 HTTP 后查分支并分别排空两个队列。实际事件与额外轮询都要记账。
    calls = 1 + len(result["cases"]) - len(result["http"]) + 3 * len(result["http"])
    calls += sum(len(items) for group in ("events", "polls") for items in result[group].values())
    require(client.calls - before == calls, "实际分支、队列或业务 RPC 次数不符")


def run(payload):
    from c_identity import listeners

    pid = payload["pid"]
    proc, data = Path("/proc") / str(pid), Path(os.environ["SEAFILE_DATA_DIR"])
    wait_for(lambda: listeners(proc, data / "seafile.sock", 8082), "Unix socket 与 HTTP 监听归属不符")
    client = rpc.client_for(pid)
    report = {"client_sha256": form.web.identity(pid, payload["config"], None), "port": 8082,
              "repo_count": client.seafile_count_repos()}
    require(client.peer == pid and report["repo_count"] == 12, "实际进程或权限快照库数量不符")
    replay(client, payload, report)
    report["objects"] = inventory(data, payload["symbols"]["repo"])
    if payload["queries"]:
        report["rows"] = form.sqlite_rows(data, payload["queries"])
    return report


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
