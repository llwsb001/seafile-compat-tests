"""在隔离进程中核实原版客户端、上传偏移、分支、目录及每条 HTTP 消息的事件。"""

from copy import deepcopy
import json
import os
from pathlib import Path
import re
import sys
import time

import blocks_resume_http as http
from ccnet_probe import call
import multipart_probe as form
import read_rpc_matrix as rpc
from read_rpc_matrix import canonical, require
from zip_tasks_probe import TEMP, digest_case, substitute, wait_for

OFFSET = "seafile_get_upload_tmp_file_offset"
ZERO = {"offset-resets-on-mtime-change", "offset-cleared-after-success", "c-sees-no-upload-temp-file",
        "ajax-update-no-offset", "c-handoff-cleared"}


def clean():
    # 共享分片由宿主用数据库行、扩展属性和实际字节核实。
    return all(p.parent == TEMP / "cluster-shared" for p in form.temporary_files())


def directory_case(result, files):
    """多个未指定 mtime 的文件可能在同一秒发布，按已核实过的目录位置逐项归一化。"""
    text, raw, decoded = deepcopy(result)
    entries = raw["ret"] or []
    positions = iter(enumerate(entries))

    def normalize(match):
        index, entry = next(positions)
        require(int(match[2]) == entry["mtime"], "原文与目录修改时间不符")
        if not files[entry["obj-name"]].get("dynamic"):
            return match[0]
        entry["mtime"] = decoded["ret"][index]["mtime"] = 0
        return match[1] + "0"

    text, count = re.subn(r'("mtime"\s*:\s*)(\d+)(?=[\s,}])', normalize, text)
    require(count == len(entries) and json.loads(text) == raw and decoded == rpc.expected_decoded(form.LIST, raw),
            "目录归一化后原文或客户端投影不符")
    return digest_case([form.LIST, "$repo", "$head", "/"], text, raw, decoded)


def event_plan(step, record, repo, owner):
    route = step["http"]["path"].split("/")[1]
    expected = {}
    if step.get("writes"):
        expected["event"] = {"msg_type": "repo-update", "repo_id": repo, "commit_id": record["head"]}
    count, kind = None, "web-file-upload"
    if route == "upload-raw-blks-api" and step["http"]["method"] == "POST":
        count = record["content_length"]
    elif route in ("upload-api", "upload-aj") and step.get("writes"):
        item, = step["writes"]
        count = len(item["text"].encode())
    elif route == "files":
        count, kind = record["files"]["handoff.txt"]["size"], "web-file-download"
    if count is not None:
        expected["stats"] = {"msg_type": kind, "user_name": owner, "repo_id": repo, "bytes": count}
    return expected


class Session(form.Session):
    def rpc(self, step):
        request = step["rpc"]
        if request[0] != OFFSET:
            return super().rpc(step)
        args, name = substitute(request, self.symbols), step["name"]
        expected = 0 if name in ZERO else 4
        deadline = time.monotonic() + 5
        while True:
            text, raw, decoded = call(self.client, args)
            require(set(raw) == {"ret"} and type(raw["ret"]) is int and raw == decoded, "偏移原文或解码不符")
            case = digest_case(request, text, raw, decoded)
            case["offset"] = raw["ret"]
            if raw["ret"] == expected:
                break
            require(step.get("await_ret") == expected == 0 and raw["ret"] == 8 and time.monotonic() < deadline,
                    f"上传偏移不符，预期 {expected}")
            self.out["polls"].setdefault(name, []).append(case)
            time.sleep(.02)
        if "history" in step:
            case["historical_match"] = canonical(raw) == canonical(step["history"]["rpc"])
        return case

    def http(self, step):
        name, rid, polls = step["name"], self.symbols["repo"], []
        case, record = http.exchange(step, self.symbols | self.tokens, self.head, self.files, polls)
        wait_for(clean, "请求结束后残留接收或索引文件")
        head, branch_result = form.branch(self.client, rid)
        record["branch"] = digest_case(["seafile_branch_gets", "$repo"], *branch_result)
        require((head != self.head) == bool(step.get("writes")), "实际 master 变化与预期不符")
        self.head = head
        if alias := step.get("capture"):
            require(step["capture_key"] == "head_commit_id", "未知 HTTP 捕获字段")
            self.capture(alias, head)
        if "progress" in case:
            key = step["http"]["query"]["X-Progress-ID"]
            self.capture(key, [record["content_length"], record["sent_bytes"]])
        for item in step.get("writes", []):
            self.files[item["name"]] = {"text": item["text"], "mtime": item["mtime"], **http.file_info(step, item)}
        result = call(self.client, [form.LIST, rid, head, "/"])
        form.check_directory(result[1], self.files, record["window"])
        case.update(branch=form.branch_case(branch_result), directory=directory_case(result, self.files))
        record.update(head=head, directory=digest_case([form.LIST, "$repo", "$head", "/"], *result),
                      files={k: {f: v[f] for f in ("id", "size", "mtime")} for k, v in self.files.items()})
        expected = event_plan(step, record, rid, self.symbols["owner"])
        self.out["events"][name], case["events"] = form.events(self.client, expected, record["clocks"][0], polls)
        if polls:
            self.out["polls"][name] = polls
        self.out["http"][name] = record
        return case


def run(payload):
    from c_identity import listeners

    pid = payload["pid"]
    proc, data = Path("/proc") / str(pid), Path(os.environ["SEAFILE_DATA_DIR"])
    wait_for(lambda: listeners(proc, data / "seafile.sock", 8082), "Unix socket 与 HTTP 端口归属不符")
    client = rpc.client_for(pid)
    report = {"client_sha256": form.web.identity(pid, payload["config"], None), "port": 8082,
              "repo_count": client.seafile_count_repos()}
    require(client.peer == pid and clean(), "实际进程或初始临时文件不符")
    Session(client, payload, report).run(payload["steps"])
    if payload["queries"]:
        report["rows"] = form.sqlite_rows(data, payload["queries"])
    require(clean(), "批次残留临时文件")
    return report


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
