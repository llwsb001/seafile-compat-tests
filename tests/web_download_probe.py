"""在目标进程的隔离网络内逐字核对下载响应。只把校验后的别名和摘要交给比较器。"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import re
import socket
import sys
from threading import Barrier
import time
from uuid import UUID

from ccnet_probe import call
import read_rpc_matrix as rpc
from read_rpc_matrix import canonical, require, sha
import web_access_probe as web
from web_download_http import exchange, LARGE, CHUNK
from zip_tasks_archive import bodies, digest
from zip_tasks_probe import clocks, digest_case, normalize_event, substitute, wait_for, window, TEMP

STATS = "seaf_server.stats"
SOURCE = Path("/tmp/download-fixture-input")


def setup(client, payload, result):
    inputs = bodies(payload["inputs"])
    symbols = payload["symbols"]
    captures = {}
    result["inputs"] = {k: {"sha256": digest(v), "size": len(v)} for k, v in inputs.items()}
    large = inputs["large_source"]
    chunks = [hashlib.sha1(b).hexdigest() for b in (large[:CHUNK], large[CHUNK:])]
    require(len(large) == LARGE and hashlib.sha1(inputs["small_source"]).hexdigest() == symbols["block"]
            and not inputs["empty_source"], "冻结输入不符")
    for step in payload["setup"]:
        request = step["rpc"]
        upload = request[0] == "seafile_post_file"
        if upload:
            key = request[2][1:]
            symbols[key] = str(SOURCE)
            with SOURCE.open("xb") as out:
                out.write(inputs[key])
        try:
            text, raw, decoded = call(client, substitute(request, {**symbols, **captures}))
            require(raw == decoded and set(raw) == {"ret"}, "造数错误或解码差异")
            value = raw["ret"]
            if field := step.get("capture"):
                require(re.fullmatch(step["capture_pattern"], value) and
                        (field not in ("virtual", "encrypted") or str(UUID(value)) == value), "造数标识错误")
                captures[field] = value
            elif request[0] == "seafile_list_file_blocks":
                require(value == "\n".join(chunks) + "\n", "两块次序或原文不符")
            else:
                require(value == 0, "原版下载造数失败")
            case = {"name": step["name"], **digest_case(request, text, raw, decoded)}
            if upload:
                require(SOURCE.read_bytes() == inputs[key], "导入修改了临时文件")
                case["input_sha256"] = digest(inputs[key])
            result["cases"].append(case)
        finally:
            SOURCE.unlink(missing_ok=True)
    result["objects"] = dict(captures, first=chunks[0], second=chunks[1])
    size = len(large) + len(inputs["small_source"])
    for key, expected in (("repo", size), ("virtual", size), ("encrypted", 25)):
        deadline = time.monotonic() + 20
        request = ["seafile_server_repo_size", (symbols | captures)[key]]
        polls = result["polls"][key] = []
        while True:
            response = call(client, request)
            polls.append(digest_case([request[0], "$" + key], *response))
            if response[1] == {"ret": expected}:
                break
            require(time.monotonic() < deadline, f"{key} 统计未收敛")
            time.sleep(.05)


def temporary_files():
    return {p.relative_to(TEMP): digest(p.read_bytes()) if p.is_file() else None for p in TEMP.rglob("*")}


def run(payload):
    from c_identity import listeners

    pid = payload["pid"]
    proc = Path("/proc") / str(pid)
    pipe = Path(os.environ["SEAFILE_DATA_DIR"]) / "seafile.sock"
    wait_for(lambda: listeners(proc, pipe, 8082), "Unix socket 与 HTTP 监听归属不符")
    client = rpc.client_for(pid)
    result = {"client_sha256": web.identity(pid, payload["config"], None), "port": 8082,
              "repo_count": client.seafile_count_repos(), "cases": [], "polls": {}}
    require(client.peer == pid and not SOURCE.exists(), "初始进程或临时目录不符")
    initial = temporary_files()
    if "setup" in payload:
        setup(client, payload, result)
    else:
        rid, path, oid = payload["check"]
        require(client.seafile_get_file_id_by_path(rid, path) == oid, "实际数据与停写输入不同")
        before = client.calls
        Session(client, payload, result).run()
        count = sum("rpc" in step for step in payload["steps"])
        require(client.calls - before == count + sum(map(len, result["polls"].values())), "实际 RPC 调用数不符")
    require(not SOURCE.exists() and initial == temporary_files(), "残留临时输入")
    return result


def masked(data, mask):
    return bytes(a ^ b for a, b in zip(data, bytes.fromhex(mask), strict=True))


class Session:
    def __init__(self, client, payload, result):
        self.client, self.payload, self.out = client, payload, result
        self.symbols, self.inputs = payload["symbols"], bodies(payload["inputs"])
        self.tokens, self.signed = {}, {}
        self.connection = self.event = None
        self.initial = temporary_files()
        self.out.update(issued={}, http={})
        if old := payload["previous"]:
            token = masked(bytes.fromhex(old["encoded"]), old["mask"]).decode()
            require(sha(token) == old["sha256"], "交接签发值不符")
            self.tokens[old["alias"]] = token
            self.out["previous_sha256"] = sha(token)

    def pop(self, step):
        request = step["rpc"]
        deadline = time.monotonic() + 5
        while True:
            response = call(self.client, request)
            value = response[1]["ret"]
            if self.event is None:
                require(response[1] == {"ret": None}, "意外的统计或库事件")
                if step["name"] == "block-head-stats":
                    return {"method": request[0], "request": sha(canonical(request)), "raw": sha("block-head-stats"),
                            "decoded": sha("block-head-stats"), "error": None, "result": "head-optional"}
                return {**digest_case(request, *response), "result": None}
            require(request[1] == STATS, "下载后未取统计消息")
            if value is not None:
                break
            require(time.monotonic() < deadline and response[1] == {"ret": None}, "未取得预期下载统计")
            self.out["polls"].setdefault(step["name"], []).append(digest_case(request, *response))
            time.sleep(.02)
        expected, record = self.event
        start = record["http_clocks"][0]
        record.update(event_ctime=value["ctime"], event_window=window(start, clocks()))
        normalized = normalize_event(response, expected, record["event_window"], expected["repo_id"])
        self.event = None
        if step["name"] == "block-head-stats":
            return {"method": request[0], "request": sha(canonical(request)), "raw": sha("block-head-stats"),
                    "decoded": sha("block-head-stats"), "error": None, "result": "head-optional"}
        return {**digest_case(request, *normalized), "result": expected["msg_type"], "bytes": expected["bytes"]}

    def rpc(self, step):
        request = step["rpc"]
        method = request[0]
        if method == "pop_event":
            return self.pop(step)
        args = substitute(request, {**self.symbols, **self.tokens})
        if method == web.ISSUE:
            alias = step["capture"]
            case = web.observe(self.client, {"request": args, "name": step["name"], "alias": alias}, self.tokens)
            case.update(request=sha(canonical(request)), op=request[3], once=request[-1])
            self.out["issued"][alias] = sha(self.tokens[alias])
            self.signed[alias] = request
            return case
        text, raw, decoded = call(self.client, args)
        value = raw["ret"]
        require(set(raw) == {"ret"}, "未预期的 RPC 错误")
        if method == web.QUERY:
            expected = None
            if step["access"]:
                signed = self.signed[request[1][1:]]
                _, rid, obj, op, user, _ = substitute(signed, self.symbols)
                expected = {"repo-id": rid, "obj-id": obj, "op": op, "username": user}
            require(value == expected, "令牌查询或消费次数不符")
            value = "access" if value else "null"
        elif method == "seafile_get_file_id_by_path":
            require(value == self.symbols["object"] and re.fullmatch(step["capture_pattern"], value),
                    "未查到冻结密文文件")
            value = "$object"
        else:
            require(method in ("seafile_set_passwd", "seafile_unset_passwd") and value == 0, "解锁或清除密码失败")
        return {**digest_case(request, text, raw, decoded), "result": value}

    def request(self, step, barrier=None):
        mode = step.get("connection")
        if mode == "open":
            self.connection = socket.create_connection(("127.0.0.1", 8082), timeout=10)
            return exchange(self, step, self.connection)
        if mode == "reuse":
            require(self.connection is not None, "缺少复用连接")
            with self.connection as sock:
                self.connection = None
                return exchange(self, step, sock)
        with socket.create_connection(("127.0.0.1", 8082), timeout=10) as sock:
            return exchange(self, step, sock, barrier)

    def http(self, step):
        concurrency = step.get("concurrency")
        if concurrency:
            barrier = Barrier(concurrency)
            with ThreadPoolExecutor(max_workers=concurrency) as pool:
                replies = list(pool.map(lambda _: self.request(step, barrier), range(concurrency)))
            self.out["concurrent"] = [case["status"] for case, _, _ in replies]
            require(sorted(self.out["concurrent"]) == [200] + [403] * 7, "八个并发 HTTP 请求未恰好成功一次")
            replies.sort(key=lambda reply: reply[0]["status"])
        else:
            replies = [self.request(step)]
        for i, (case, record, event) in enumerate(replies, 1):
            name = step["name"] + (f"-{i}" if concurrency else "")
            self.out["http"][name] = record
            self.out["cases"].append({**case, "name": name})
            if event:
                require(self.event is None, "未先读取上一次统计")
                self.event = event, record

    def run(self):
        for step in self.payload["steps"]:
            try:
                if delay := step.get("wait_seconds"):
                    start = time.monotonic_ns()
                    time.sleep(delay)
                    self.out["wait_ns"] = time.monotonic_ns() - start
                    require(self.out["wait_ns"] >= delay * 1_000_000_000, "等待过期时间不足")
                if "http" in step:
                    self.http(step)
                else:
                    self.out["cases"].append({**self.rpc(step), "name": step["name"]})
                require(temporary_files() == self.initial, "下载期间有额外临时文件")
            except Exception as exc:
                reason = str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__
                raise rpc.MatrixError(f"{step['name']} {reason}") from None
        require(self.connection is None and self.event is None, "仍有未核对的连接或统计")
        if save := self.payload["save"]:
            self.out["relay"] = masked(self.tokens[save].encode(), self.payload["mask"]).hex()


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
