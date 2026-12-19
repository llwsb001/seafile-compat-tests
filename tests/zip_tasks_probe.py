"""在实际服务的 Linux 容器中回放 ZIP 任务。业务原文只在容器内校验。"""

from contextlib import ExitStack
import ctypes
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
from uuid import UUID
from zipfile import is_zipfile

from ccnet_probe import call
import read_rpc_matrix as rpc
from read_rpc_matrix import canonical, require, sha
import web_access_probe as web
import zip_tasks_archive as archive

PROGRESS = "seafile_query_zip_progress"
CANCEL = "cancel_zip_task"
STATS = "pop_event"
RELAY = Path("/tmp/zip-restart")
TEMP = Path("/tmp/seaf/seafile-data/httptemp")


# 镜像里的 glibc time(NULL) 在整秒附近可能仍返回上个内核时钟滴答的秒值。
# 记录两种时钟的原始读数，只接受该次调用实际覆盖的秒，不加固定宽限。
C_TIME = ctypes.CDLL(None).time
C_TIME.argtypes = [ctypes.c_void_p]
C_TIME.restype = ctypes.c_long


def clocks():
    return [C_TIME(None), time.time_ns()]


def window(start, end):
    return [min(start[0], start[1] // 1_000_000_000), max(end[0], end[1] // 1_000_000_000)]


def substitute(value, symbols):
    if isinstance(value, str) and value.startswith("$"):
        return symbols[value[1:]]
    if isinstance(value, list):
        return [substitute(x, symbols) for x in value]
    if isinstance(value, dict):
        return {k: substitute(v, symbols) for k, v in value.items()}
    return value


def digest_case(request, text, raw, decoded):
    return {"method": request[0], "request": sha(canonical(request)), "raw": sha(text),
            "json": sha(canonical(raw)), "decoded": sha(canonical(decoded)), "error": raw.get("err_code")}


def setup(client, specs, result):
    base, encrypted, large = (specs[k] for k in ("internal", "zip-encrypted", "zip-size-limit"))
    inputs = archive.bodies(large["inputs"])
    inputs["stream"] = archive.stream_data()
    result["inputs"] = {k: {"sha256": archive.digest(v), "size": len(v)} for k, v in inputs.items()}
    symbols = dict(base["symbols"])
    path = Path("/tmp/zip-fixture-input")
    actions = [*base["c_setup"], large["c_setup"][-3],
               {**large["c_setup"][-2], "name": "read-large-root", "capture": "large_root"},
               {"name": "write-stream", "rpc": ["seafile_post_file", "$repo", "$stream", "/", "stream.bin", "$owner"]}]
    secret = dict(encrypted["symbols"])
    for group, steps in ((symbols, actions), (secret, encrypted["c_setup"])):
        for step in steps:
            method = step["rpc"][0]
            if method == "seafile_post_file":
                alias = step["rpc"][2][1:]
                with path.open("xb") as out:
                    out.write(inputs[alias])
                group[alias] = str(path)
            try:
                text, raw, decoded = call(client, substitute(step["rpc"], group))
            finally:
                path.unlink(missing_ok=True)
            value = raw["ret"]
            if name := step.get("capture"):
                require(re.fullmatch(step["capture_pattern"], value) and
                        (name != "repo" or str(UUID(value)) == value), "造数对象标识不符")
                group[name] = value
            else:
                require(raw == decoded == {"ret": 0}, "原版 ZIP 造数失败")
            result["cases"].append({"name": step["name"], **digest_case(step["rpc"], text, raw, decoded)})
    result["objects"] = dict(root=symbols["root"], file_id=symbols["file_id"], large_root=symbols["large_root"],
                             encrypted=secret["repo"], encrypted_root=secret["root"])
    size = sum(len(v) for v in inputs.values()) + len(inputs["content_a"])
    for repo, expected in ((symbols["repo"], size), (secret["repo"], len(inputs["content_a"]))):
        deadline = time.monotonic() + 25
        while call(client, ["seafile_server_repo_size", repo])[1] != {"ret": expected}:
            require(time.monotonic() < deadline, "造数后库大小未收敛")
            time.sleep(.05)


def progress(value):
    parsed = json.loads(value)
    require(set(parsed) == {"total", "zipped", "failed", "canceled", "failed_reason"}
            and all(type(parsed[k]) is int for k in ("total", "zipped", "failed", "canceled"))
            and 0 <= parsed["zipped"] <= parsed["total"]
            and parsed["failed"] in (0, 1) and parsed["canceled"] in (0, 1)
            and ((parsed["failed_reason"] in ("internal error", "size too large")) if parsed["failed"]
                 else parsed["failed_reason"] == ""), "进度字段错误")
    return parsed


def wait_for(condition, message):
    deadline = time.monotonic() + 8
    while not condition():
        require(time.monotonic() < deadline, message)
        time.sleep(.01)


def normalize_event(response, expected, window, repo):
    text, raw, decoded = response
    event = raw["ret"]
    require(event is not None and set(event) == {"content", "ctime"} and json.loads(event["content"]) == expected,
            "下载事件内容不符")
    stamp = event["ctime"]
    require(type(stamp) is int and window[0] <= stamp <= window[1], f"下载事件时间不在窗口 {window}")
    text, count = re.subn(r'("ctime"\s*:\s*)' + str(stamp) + r'(?=[\s,}])', r'\g<1>0', text)
    require(count == 1 and text.count(repo) == 1, "下载事件时间或库 ID 数量不符")
    for obj in (raw, decoded):
        obj["ret"]["ctime"] = 0
        obj["ret"]["content"] = obj["ret"]["content"].replace(repo, "$repo")
    text = text.replace(repo, "$repo")
    require(json.loads(text) == raw == decoded, "下载事件归一化后解码不符")
    return text, raw, decoded


class Session:
    def __init__(self, client, payload, result):
        self.client, self.payload, self.out = client, payload, result
        self.symbols, self.tokens = payload["symbols"], {}
        self.issued, self.completed, self.files = {}, {}, {}
        self.initial = set(TEMP.iterdir()) if TEMP.exists() else set()
        self.event = None
        self.out.update(issued={}, polls={}, archives={})
        if old := payload["previous"]:
            token = RELAY.read_text()
            RELAY.unlink()
            require(sha(token) == payload["prior_sha256"], "重启凭据不符")
            self.tokens[old] = token

    def temps(self):
        return set(TEMP.iterdir()) - self.initial if TEMP.exists() else set()

    def acquire(self, stack):
        from cross_transfer_probe import hold
        body = archive.bodies(self.payload["inputs"])["content_b"]
        block = hashlib.sha1(body).hexdigest()
        path = TEMP.parent / "storage/blocks" / self.symbols["repo"] / block[:2] / block[2:]
        require(path.read_bytes() == body and not self.temps(), "内容块或空闲工作池不符")
        stack.enter_context(hold(path))

    def settle(self, stack):
        require(signal.sigtimedwait({signal.SIGIO}, 3), "未收到内容块打开信号")
        stack.close()
        # 必须等到所有工作线程都关闭临时 ZIP 才能查询并移除取消的进度。
        fds = Path("/proc") / str(self.payload["pid"]) / "fd"

        def closed():
            if len(self.temps()) != 6:
                return False
            for link in fds.iterdir():
                try:
                    if os.readlink(link).startswith(str(TEMP) + "/"):
                        return False
                except FileNotFoundError:
                    continue
            return all(is_zipfile(p) for p in self.temps())

        wait_for(closed, "放开租约后六个归档未完成")

    def ready(self, alias):
        if alias in self.files:
            require(is_zipfile(self.files[alias]), "已开始的任务没有完成")
            self.completed[alias] = clocks()
            return

        def complete():
            files = self.temps() - set(self.files.values())
            return len(files) == 1 and is_zipfile(next(iter(files)))

        wait_for(complete, "进度已完成但未找到完整 ZIP")
        path, = self.temps() - set(self.files.values())
        self.files[alias] = path
        self.completed[alias] = clocks()
        require(path.stat().st_mode & 0o777 == 0o600, "ZIP 临时文件权限不符")

    def rpc(self, step):
        spec = step.get("zip_progress")
        request = [PROGRESS, spec["token"]] if spec else step["rpc"]
        method = request[0]
        if method == web.ISSUE:
            alias = step.get("capture")
            concrete = substitute(request, self.symbols)
            concrete[2] = json.dumps(concrete[2]["json"], ensure_ascii=False)
            start = clocks()
            case = web.observe(self.client, {"request": concrete, "name": step["name"], "alias": alias}, self.tokens)
            case.update(request=sha(canonical(request)), op=request[3])
            if alias:
                self.out["issued"][alias] = sha(self.tokens[alias])
                self.issued[alias] = (start, request[3])
            else:
                require(case["result"] == "error" and case["error"] == 500, "未拒绝错误的 ZIP 选择")
            return case
        args = substitute(request, {**self.symbols, **self.tokens})
        polls = []
        deadline = time.monotonic() + 10
        if step.get("queued"):
            time.sleep(.1)
        while True:
            response = call(self.client, args)
            text, raw, decoded = response
            value = raw["ret"]
            require("err_code" not in raw, "意外的 RPC 错误")
            if method == PROGRESS and value is not None:
                value = progress(value)
                wanted = 1 if step.get("partial") else value["total"]
                if (value["failed"] or value["canceled"] or value["zipped"] >= wanted
                        or not (step.get("partial") or spec and spec["readiness"] == "ready")):
                    break
            elif method != STATS or value is not None or self.event is None:
                break
            require(time.monotonic() < deadline, "等待 ZIP 或下载事件超时")
            polls.append({**digest_case(request, text, raw, decoded), "value": value})
            time.sleep(.02)
        if polls:
            self.out["polls"][step["name"]] = polls
        if method == PROGRESS:
            if step.get("partial"):
                require(value and (value["zipped"], value["total"]) == (1, 3), "阻塞时未到 1/3")
                path, = self.temps() - set(self.files.values())
                self.files[request[1][1:]] = path
            if step.get("queued"):
                require(value and (value["zipped"], value["total"]) == (0, 1) and len(self.temps()) == 5,
                        "第六个任务未排队")
            if spec and spec["readiness"] == "ready":
                require(value is not None, "任务提前消失")
                if not value["failed"] and not value["canceled"]:
                    self.ready(spec["token"][1:])
            if value is not None and value["canceled"]:
                require(self.files.pop(request[1][1:]) not in self.temps(), "已查询取消终态但归档仍在")
        elif method == STATS:
            if self.event is None:
                require(value is None, "未成功下载却有统计事件")
            else:
                expected, start, record = self.event
                record.update(event_ctime=value["ctime"], event_window=window(start, clocks()))
                text, raw, decoded = normalize_event(response, expected, record["event_window"], self.symbols["repo"])
                value = expected["msg_type"]
                self.event = None
            if step["name"] == "head-with-range-stats":
                return {"method": request[0], "request": sha(canonical(request)),
                        "raw": sha("head-with-range-stats"), "decoded": sha("head-with-range-stats"),
                        "error": None, "result": "head-optional"}
        elif method == web.QUERY:
            expected = {"repo-id": self.symbols["repo"], "username": self.symbols["owner"],
                        "obj-id": json.dumps({"dir_name": "归档"}, ensure_ascii=False), "op": request[1][1:]}
            require(value == (expected if step["name"].endswith("-query") else None), "外部模式消费结果不符")
            value = "access" if value is not None else None
        else:
            require(method in (CANCEL, "seafile_set_passwd") and value == 0, "取消或解锁结果不符")
            if method == CANCEL and request[1][1:] in self.files:
                require(self.files[request[1][1:]] in self.temps(), "取回取消进度前归档已被删除")
        return {**digest_case(request, text, raw, decoded), "result": value}

    def http(self, step):
        spec = step["http"]
        path = spec["path"]
        alias, = re.findall(r"\{([\w-]+)\}", path)
        expected = spec.get("response") == "zip"
        temp = self.files.get(alias)
        before = temp.read_bytes() if temp else None
        start = clocks()
        wire = archive.exchange(archive.request_bytes(spec, path.format_map({**self.symbols, **self.tokens})))
        end = clocks()
        head, body = wire.split(b"\r\n\r\n", 1)
        status, headers, normalized, last_modified = archive.headers(
            head, window(start, end), spec.get("response_date_filename"))
        case = {"method": spec["method"], "request": archive.digest(archive.request_bytes(spec, path)),
                "status": status, "headers": headers, "size": len(body)}
        header_map = dict(headers)
        is_head = spec["method"] == "HEAD"
        if status == 304:
            require(header_map.get("content-length") in (None, "0") and not body, "304 响应不应包含正文")
        elif is_head and expected and body == b"":
            require(header_map.get("content-length") == str(len(before)), "HEAD 响应 Content-Length 不符")
        else:
            require(header_map.get("content-length") == str(len(body)), "正文长度与 Content-Length 不符")
        if expected:
            require(status == 200 and (before == body or (is_head and body == b""))
                    and header_map.get("content-type") == "application/zip",
                    "HTTP ZIP 与已生成的文件不同")
            kind = step.get("kind") or ("multi" if spec.get("response_date_filename") else
                                        "encrypted" if step["name"] == "download-decrypted-archive" else "folder")
            entries = archive.entries(kind, archive.bodies(self.payload["inputs"]), step.get("entry_prefix", "归档/"))
            issued, op = self.issued[alias]
            record = self.out["archives"][step["name"]] = {
                "original_sha256": archive.digest(before), "wire_sha256": archive.digest(wire),
                "window": window(issued, self.completed[alias]), "zip_clocks": [issued, self.completed[alias]],
                "http_window": window(start, end), "http_clocks": [start, end], "last_modified": last_modified,
            }
            inspected, case["zip"], record["mtime"] = archive.inspect_archive(
                before, entries, spec["zip_encoding"], record["window"])
            if body:
                event = "link-file-download" if op.endswith("-link") else "web-file-download"
                self.event = ({"msg_type": event, "user_name": self.symbols["owner"],
                               "repo_id": self.symbols["repo"], "bytes": len(inspected)}, start, record)
            body = b"" if is_head else inspected
            case["size"] = len(body)
        else:
            require(status in (304, 400, 403, 500), "意外 HTTP 结果")
        if status in (200, 304):
            require(temp is not None, "未完成任务却已返回")
            wait_for(lambda: not temp.exists(), "正常下载或缓存命中后 ZIP 未清除")
            del self.files[alias]
        elif temp:
            require(temp.read_bytes() == before, "无效路径或令牌过期改变已生成的 ZIP")
        case.update(body_sha256=archive.digest(body), raw=archive.digest(normalized + b"\r\n\r\n" + body))
        return case

    def run(self):
        with ExitStack() as lease:
            self.steps(lease)

    def steps(self, lease):
        for step in self.payload["steps"]:
            try:
                if step.get("hold"):
                    self.acquire(lease)
                if delay := step.get("wait_seconds"):
                    start = time.monotonic_ns()
                    time.sleep(delay)
                    self.out["wait_ns"] = time.monotonic_ns() - start
                    require(self.out["wait_ns"] >= int(delay * 1e9), "等待过期时间不足")
                case = self.http(step) if "http" in step else self.rpc(step)
                case.update(name=step["name"])
                if case["method"] != web.ISSUE:
                    case.update(temp_files=len(self.temps()))
                self.out["cases"].append(case)
                if step.get("release"):
                    self.settle(lease)
            except Exception as exc:
                reason = str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__
                raise rpc.MatrixError(f"{step['name']} {reason}") from None
        require(self.temps() == set(self.files.values()) and self.event is None, "有未跟踪的临时文件或下载事件")
        if save := self.payload["save"]:
            with os.fdopen(os.open(RELAY, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
                stream.write(self.tokens[save])


def run(payload):
    from c_identity import listeners

    pid = payload["pid"]
    port = None if payload["external"] else 8082
    proc = Path("/proc") / str(pid)
    pipe = Path(os.environ["SEAFILE_DATA_DIR"]) / "seafile.sock"
    wait_for(lambda: listeners(proc, pipe, port), "RPC 或 HTTP 监听归属不符")
    digest = web.identity(pid, payload["config"], "false" if payload["external"] else None)
    client = rpc.client_for(pid)
    result = {"client_sha256": digest, "port": port, "repo_count": client.seafile_count_repos(), "cases": []}
    require(client.peer == pid, "RPC 实际进程不符")
    if "setup" in payload:
        setup(client, payload["setup"], result)
    else:
        symbols = payload["symbols"]
        expected = symbols["encrypted_root" if symbols["repo"] == symbols["encrypted"] else "large_root"]
        require(client.seafile_get_dir_id_by_path(symbols["repo"], "/归档") == expected,
                "实际读取的库与停写副本不同")
        before = client.calls
        Session(client, payload, result).run()
        fixed = sum("http" not in step for step in payload["steps"])
        require(client.calls - before == fixed + sum(map(len, result["polls"].values())), "实际 RPC 调用次数不符")
    return result


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
