"""在同一隔离核心内验证原版客户端、HTTP、临时文件、库事件和统计。"""

from contextlib import closing
from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sqlite3
import sys
import time
from uuid import UUID

from ccnet_probe import call
from multipart_http import exchange, file_info
import read_rpc_matrix as rpc
from read_rpc_matrix import canonical, require, sha
import web_access_probe as web
from zip_tasks_probe import TEMP, clocks, digest_case, normalize_event, substitute, wait_for, window

SYNC = "seafile_generate_repo_token"
LIST = "seafile_list_dir_by_path"


def mask(data, key):
    return bytes(a ^ b for a, b in zip(data, bytes.fromhex(key), strict=True))


def resumed(previous):
    tokens = {}
    for alias, item in previous.items():
        token = mask(bytes.fromhex(item["encoded"]), item["mask"]).decode()
        require(sha(token) == item["sha256"] and token not in tokens.values(), "中继签发值身份或唯一性不符")
        tokens[alias] = token
    return tokens


def sqlite_rows(data, queries):
    with closing(sqlite3.connect((data / "seafile.db").as_uri() + "?mode=ro", uri=True)) as conn:
        conn.create_function("fingerprint", 1, lambda value: sha(value) if value is not None else None)
        conn.execute("BEGIN")
        return {name: conn.execute(sql).fetchall() for name, sql in queries.items()}


def temporary_files():
    return [p for root in (TEMP, TEMP.parent / "tmpfiles") for p in root.rglob("*") if not p.is_dir()]


def branch(client, rid):
    result = call(client, ["seafile_branch_gets", rid])
    entry, = result[1]["ret"]
    head = entry["commit-id"]
    require(re.fullmatch("[0-9a-f]{40}", head) and result[1] == {
        "ret": [{"name": "master", "repo-id": rid, "commit-id": head}]}, "分支、库或提交标识不符")
    return head, result


def branch_case(result):
    text, raw, decoded = deepcopy(result)
    for key, alias in (("repo-id", "$repo"), ("commit-id", "$head")):
        literal = json.dumps(raw["ret"][0][key])
        require(text.count(literal) == 1, "分支动态字段缺失或重复")
        text = text.replace(literal, json.dumps(alias))
        raw["ret"][0][key] = decoded["ret"][0][key.replace("-", "_")] = alias
    require(json.loads(text) == raw and decoded == rpc.expected_decoded("seafile_branch_gets", raw),
            "分支归一化后原文或客户端投影不符")
    return digest_case(["seafile_branch_gets", "$repo"], text, raw, decoded)


def directory_case(result, files):
    text, raw, decoded = deepcopy(result)
    for i, entry in enumerate(raw["ret"] or []):
        # 只有原版接管时未传 last_modify。初次读回时已核对调用窗口，随后每次必须仍是同一个值。
        if files[entry["obj-name"]].get("dynamic"):
            pattern = r'("mtime"\s*:\s*)' + str(entry["mtime"]) + r'(?=[\s,}])'
            text, count = re.subn(pattern, r'\g<1>0', text)
            require(count == 1, "动态修改时间缺失或重复")
            entry["mtime"] = decoded["ret"][i]["mtime"] = 0
    require(json.loads(text) == raw and decoded == rpc.expected_decoded(LIST, raw),
            "目录归一化后原文或客户端投影不符")
    return digest_case([LIST, "$repo", "$head", "/"], text, raw, decoded)


def check_directory(raw, files, period=None):
    """分支和目录读回后验证每个静态属性。未指定修改时间时以本次 HTTP 的时钟为准。"""
    entries = raw["ret"] or []
    require(set(raw) == {"ret"} and [e["obj-name"] for e in entries] == sorted(files, reverse=True),
            "目录项缺失或顺序不符")
    for entry in entries:
        name = entry["obj-name"]
        item = files[name]
        if item["mtime"] is None:
            stamp = entry["mtime"]
            require(period and type(stamp) is int and period[0] <= stamp <= period[1], "文件时间超出调用窗口")
            item.update(mtime=stamp, dynamic=True)
        expected = {"obj-id": item["id"], "obj-name": name, "mode": 0o100644, "version": 1,
                    "mtime": item["mtime"], "size": item["size"], "modifier": None, "permission": None,
                    "is-locked": False, "lock-owner": None, "lock-time": 0, "is-shared": False}
        require(canonical(entry) == canonical(expected), "目录属性、文件 ID、时间或大小不符")


def event_plan(step, record, repo, owner):
    expected = {}
    if step.get("writes"):
        expected["event"] = {"msg_type": "repo-update", "repo_id": repo, "commit_id": record["head"]}
        if not step["http"]["path"].startswith("/update-api/"):
            expected["stats"] = {"msg_type": "web-file-upload", "user_name": owner,
                                 "repo_id": repo, "bytes": record["content_length"]}
    elif step["http"]["path"].startswith("/files/"):
        expected["stats"] = {"msg_type": "web-file-download", "user_name": owner,
                             "repo_id": repo, "bytes": record["files"]["memo.txt"]["size"]}
    return expected


def events(client, expected, start, polls):
    actual, cases = [], []
    for queue in ("event", "stats"):
        request = ["pop_event", "seaf_server." + queue]
        if item := expected.get(queue):
            deadline = time.monotonic() + 5
            while True:
                response = call(client, request)
                if value := response[1]["ret"]:
                    break
                require(time.monotonic() < deadline and response[1] == {"ret": None}, "未收到预期库事件或统计")
                polls.append(digest_case(request, *response))
                time.sleep(.02)
            stamp = value["ctime"]
            period = window(start, clocks())
            require(value["content"] == json.dumps(item, ensure_ascii=False), "事件或统计的内容、顺序或字节不符")
            text, raw, decoded = normalize_event(response, item, period, item["repo_id"])
            extra = {}
            if queue == "event":
                head = item["commit_id"]
                require(text.count(head) == 1, "库更新提交标识数量不符")
                text = text.replace(head, "$head")
                for obj in (raw, decoded):
                    obj["ret"]["content"] = obj["ret"]["content"].replace(head, "$head")
                extra["head"] = head
            require(json.loads(text) == raw == decoded, "事件归一化原文与解码不符")
            case = {**digest_case(request, text, raw, decoded), "type": item["msg_type"]}
            if "bytes" in item:
                case["bytes"] = item["bytes"]
            cases.append(case)
            actual.append({**case, "ctime": stamp, "window": period, **extra})
        require(call(client, request)[1] == {"ret": None}, "额外的库事件或传输统计")
    return actual, cases


class Session:
    def __init__(self, client, payload, report):
        self.client, self.out = client, report
        self.symbols, self.head, self.files = payload["symbols"], payload["head"], payload["files"]
        self.masks, self.tokens = payload["masks"], resumed(payload["previous"])
        report.update(cases=[], http={}, captures={}, events={}, polls={}, issued={}, relay={})

    def issued(self, alias):
        token = self.tokens[alias]
        self.out["issued"][alias] = sha(token)
        self.out["relay"][alias] = mask(token.encode(), self.masks[alias]).hex()

    def capture(self, alias, value):
        self.symbols[alias] = self.out["captures"][alias] = value

    def rpc(self, step):
        request, alias = step["rpc"], step.get("capture")
        method = request[0]
        args = substitute(request, self.symbols)
        if method == web.ISSUE:
            case = web.observe(self.client, {"request": args, "name": step["name"], "alias": alias}, self.tokens)
            case.update(request=sha(canonical(request)), op=request[3], once=request[5])
            self.issued(alias)
            historical = {"ret": "$" + alias}
        else:
            start = clocks()
            text, raw, decoded = call(self.client, args)
            period = window(start, clocks())
            require(set(raw) == {"ret"}, "上传相关 RPC 失败")
            value = raw["ret"]
            historical = raw
            if method in (SYNC, "seafile_create_repo"):
                require(raw == decoded and text.count(json.dumps(value)) == 1, "签发或建库结果原文不符")
                if method == SYNC:
                    require(re.fullmatch("[0-9a-f]{40}", value) and value not in self.tokens.values()
                            and alias not in self.tokens, "签发结果格式或唯一性不符")
                    self.tokens[alias] = value
                    self.issued(alias)
                else:
                    require(self.head is None and str(UUID(value)) == value and UUID(value).version == 4,
                            "建库标识不符")
                    self.capture(alias, value)
                    self.out["setup_window"] = period
                    self.head, _ = branch(self.client, value)
                    check_directory(call(self.client, [LIST, value, self.head, "/"])[1], self.files)
                text = text.replace(json.dumps(value), json.dumps("$" + alias))
                raw = decoded = historical = {"ret": "$" + alias}
            elif method == "seafile_get_file_id_by_path":
                require(value == self.files[args[2].lstrip("/")]["id"], "路径读到的文件 ID 与上传不符")
                if alias:
                    self.capture(alias, value)
                    historical = {"ret": "$" + alias}
            else:
                require(method == LIST and args[2] == self.head, "未知方法或目录提交不符")
                check_directory(raw, self.files)
                historical = json.loads(text.replace(self.symbols["memo_file"], "$memo_file"))
            case = digest_case(request, text, raw, decoded)
            if method == SYNC:
                case.update(alias=alias, result="issued")
        if "history" in step:
            case["historical_match"] = canonical(step["history"]["rpc"]) == canonical(historical)
        return case

    def http(self, step):
        name, rid = step["name"], self.symbols["repo"]
        case, record = exchange(step, self.symbols | self.tokens, self.head, self.files)
        wait_for(lambda: not temporary_files(), "请求结束后残留临时文件")
        head, branch_result = branch(self.client, rid)
        record["branch"] = digest_case(["seafile_branch_gets", "$repo"], *branch_result)
        require((head != self.head) == bool(step.get("writes")), "实际 master 变化与预期不符")
        self.head = head
        if alias := step.get("capture"):
            require(step["capture_key"] == "head_commit_id", "未知 HTTP 捕获字段")
            self.capture(alias, head)
        for item in step.get("writes", []):
            self.files[item["name"]] = {"text": item["text"], "mtime": item["mtime"], **file_info(item["text"])}
        result = call(self.client, [LIST, rid, head, "/"])
        check_directory(result[1], self.files, record["window"])
        case.update(branch=branch_case(branch_result), directory=directory_case(result, self.files))
        record.update(head=head, directory=digest_case([LIST, "$repo", "$head", "/"], *result),
                      files={k: {f: v[f] for f in ("id", "size", "mtime")} for k, v in self.files.items()})
        expected = event_plan(step, record, rid, self.symbols["owner"])
        polls = []
        self.out["events"][name], case["events"] = events(self.client, expected, record["clocks"][0], polls)
        if polls:
            self.out["polls"][name] = polls
        self.out["http"][name] = record
        return case

    def run(self, steps):
        if self.head:
            require(branch(self.client, self.symbols["repo"])[0] == self.head, "批次开始分支不符")
        for step in steps:
            name = step["name"]
            try:
                case = self.http(step) if "http" in step else self.rpc(step)
                self.out["cases"].append({**case, "name": name, "frozen": "history" in step})
            except Exception as exc:
                reason = str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__
                raise rpc.MatrixError(f"{name} {reason}") from None
        self.capture("head", self.head)
        self.out["files"] = self.files


def run(payload):
    from c_identity import listeners

    pid = payload["pid"]
    proc, data = Path("/proc") / str(pid), Path(os.environ["SEAFILE_DATA_DIR"])
    wait_for(lambda: listeners(proc, data / "seafile.sock", 8082), "Unix socket 与 HTTP 端口归属不符")
    client = rpc.client_for(pid)
    report = {"client_sha256": web.identity(pid, payload["config"], None), "port": 8082,
              "repo_count": client.seafile_count_repos()}
    require(client.peer == pid and not temporary_files(), "实际进程或初始临时文件不符")
    Session(client, payload, report).run(payload["steps"])
    if payload["queries"]:
        report["rows"] = sqlite_rows(data, payload["queries"])
    require(not temporary_files(), "批次残留临时文件")
    return report


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
