"""锁定 v7 同步写入的两组 47 步，按原阶段回放，并独立推导对象和重启读回结果。"""

from base64 import b64decode
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import re
import runpy
from types import SimpleNamespace
import zlib

HERE = Path(__file__).resolve().parent
access = SimpleNamespace(**runpy.run_path(str(HERE / "sync_access_plan.py")))
objects = SimpleNamespace(**runpy.run_path(str(HERE / "sync_write_objects.py")))
expected_merge, merged_root = objects.expected_merge, objects.merged_root
base, cc, require, PHASES, ISSUE = access.base, access.cc, access.require, access.PHASES, access.ISSUE
TRANSFER, CONFLICT = "transfer-and-concurrent-publication", "merge-same-filename"
REQUESTS = "0c05abc7dfb4f6a2ea243009e20545a5639913a93d7cdb4436299c4cc28f7e82"
HISTORY = "1fd66e3303feccb3d81b4fa76f00fe25e24c75f97cd9e02919389241505b243d"
PUBLISH = {"fast-forward-first": "left", "left-publish": "left",
           "merge-second-from-old-head": "merge", "right-publish": "merge"}
ERRORS = {"initial-commit-has-no-parent": 400, "reject-publication-without-fs": 446, "missing-fs-body": 400,
          "interrupted-fs-transfer": 400, "empty-block-transfer": 400, "missing-block-list": 446}


def frames(raw, interrupted=False):
    """第一个完整帧先落盘，第二个帧长度不足时不能把截断的内容算作已收对象。"""
    items = []
    while raw:
        require(len(raw) >= 44 and re.fullmatch(b"[0-9a-f]{40}", raw[:40]), "FS 输入帧头不符")
        oid, size = raw[:40].decode(), int.from_bytes(raw[40:44], "big")
        content, raw = raw[44:44 + size], raw[44 + size:]
        if len(content) < size:
            require(interrupted and len(items) == 1, "FS 输入短帧位置不符")
            return items
        stream = zlib.decompressobj()
        data = stream.decompress(content)
        require(stream.eof and not stream.unused_data and hashlib.sha1(data).hexdigest() == oid, "FS 原始输入对象不符")
        items.append((oid, content))
    require(not interrupted, "未复现 FS 中断")
    return items


def derive(spec, nickname=None):
    symbols = spec["symbols"]
    bodies = {step["name"]: b64decode(step["http"]["body_base64"], validate=True)
              for phase in PHASES for step in spec[phase] if "body_base64" in step.get("http", {})}
    for side in ("left", "right"):
        prefix = side + "_"
        raw = bodies[side + "-put-commit"]
        commit = json.loads(raw)
        stored = bodies.get(side + "-recv-fs", bodies.get("retry-fs-transfer"))
        (root, directory), (oid, file) = frames(stored)
        entry, = json.loads(zlib.decompress(directory))["dirents"]
        block = bodies[side + "-put-block"]
        fields = {"root_id": root, "file_id": oid, "filename": entry["name"], "size": len(block),
                  "mtime": commit["ctime"], "block_id": hashlib.sha1(block).hexdigest()}
        for key, value in fields.items():
            require(symbols.setdefault(prefix + key, value) == value, "冻结符号与上传内容不符")
        require(commit["repo_id"] == symbols["repo"] and commit["creator_name"] == symbols["owner"]
                and commit["commit_id"] == objects.commit_id(raw) == symbols[prefix + "commit_id"]
                and commit["root_id"] == root and commit["parent_id"] == symbols["base"]
                and commit["second_parent_id"] is None and entry == objects.entry(symbols, side)
                and json.loads(zlib.decompress(file)) == {"block_ids": [fields["block_id"]], "size": len(block),
                                                          "type": 1, "version": 1}, "提交、目录、文件或块关联不符")
    if "interrupted-fs-transfer" in bodies:
        partial, complete = bodies["interrupted-fs-transfer"], bodies["retry-fs-transfer"]
        require(complete.startswith(partial) and frames(partial, True) == frames(complete)[:1]
                and complete == bodies["retry-fs-on-restart"]
                and bodies["left-put-commit"] == bodies["retry-commit-on-restart"]
                and bodies["left-put-block"] == bodies["duplicate-left-block"], "重传内容或中断位置不符")
    if symbols["left_filename"] == symbols["right_filename"]:
        stem, ext = symbols["right_filename"].rsplit(".", 1)
        stamp = datetime.fromtimestamp(symbols["right_mtime"], timezone.utc).strftime("%Y-%m-%d-%H-%M-%S")
        author = symbols["owner"] if nickname is None else nickname
        symbols["conflict_name"] = f"{stem} (SFConflict {author} {stamp}).{ext}"
    data = json.dumps(merged_root(symbols), sort_keys=True, ensure_ascii=False).encode()
    symbols["merge_root_id"] = hashlib.sha1(data).hexdigest()


def supplement(profiles):
    transfer, conflict = profiles[TRANSFER], profiles[CONFLICT]
    http = {step["name"]: step["http"] for phase in PHASES for step in transfer[phase] if "http" in step}
    commit, head = http["left-put-commit"], http["fast-forward-first"]
    denied = []
    for route, source in (("commit", commit), ("fs", http["retry-fs-transfer"]),
                          ("block", http["left-put-block"]), ("publish", head)):
        denied.append({"name": "no-token-" + route, "http": dict(source, headers={}), "status": 400})
    # ew== 解码为单个左花括号，和空请求分别覆盖提交解析与长度检查。
    for name, body in (("empty-commit", ""), ("invalid-commit", "ew==")):
        denied.append({"name": name, "http": dict(commit, body_base64=body), "status": 400})
    for name, query, status in (("missing-head", {}, 400), ("invalid-head", {"head": "bad"}, 400),
                                ("absent-commit", head["query"], 500)):
        denied.append({"name": name, "http": dict(head, query=query), "status": status})
    transfer["steps"][2:2] = denied

    def get(name, path):
        return access.get(name, "repo", path, "token")

    directory = ["seafile_list_dir_by_path", "$repo", "$merge", "/"]
    transfer["after_restart"][1:1] = [
        get("restart-left-commit", "commit/{left_commit_id}"),
        {"name": "restart-fs", "http": http["partial-transfer-does-not-publish"]},
        {"name": "restart-blocks", "http": dict(http["partial-transfer-does-not-publish"],
            path="/repo/{repo}/check-blocks/", json=["$left_block_id", "$right_block_id"])},
    ]
    transfer["after_c_handoff"] += [
        get("handoff-merge", "commit/{merge}"), {"name": "handoff-entries", "rpc": directory},
    ]
    conflict["after_restart"] = [
        get("restart-head", "commit/HEAD"), get("restart-merge", "commit/{merge}"),
        {"name": "restart-entries", "rpc": directory},
        get("restart-original", "block/{left_block_id}"), get("restart-conflict-copy", "block/{right_block_id}"),
    ]
    conflict["after_c_handoff"] += [get("handoff-head", "commit/HEAD"), get("handoff-merge", "commit/{merge}")]


def plan(*, nickname=None):
    manifest = cc.frozen("v7/manifest.json", base.MANIFEST)
    profiles = cc.frozen("v7/sync-write.json", REQUESTS)["profiles"]
    history = cc.frozen("v7/sync-write.expected.json", HISTORY)
    counts = {TRANSFER: [12, 15, 5], CONFLICT: [12, 0, 3]}
    require(manifest["v2_manifest_sha256"] == base.data.MANIFEST and profiles.keys() == history.keys() == counts.keys(),
            "v7 同步写入源样本或分组不符")
    for name, spec in profiles.items():
        config = {"fileserver": {"verify_client_blocks_after_sync": True}} if name == TRANSFER else {}
        require(spec["management"] and spec["snapshot"] == "permissions" and spec.get("config", {}) == config
                and [len(spec.setdefault(phase, [])) for phase in PHASES] == counts[name], "v7 写入配置或步骤数不符")
        for phase in PHASES:
            for step, answer in zip(spec[phase], history[name].get(phase, []), strict=True):
                require(step["name"] == answer["name"] and ("http" in step) == ("http" in answer), "冻结步骤错位")
                step["history"] = answer
        derive(spec, nickname if name == CONFLICT else None)
    supplement(profiles)
    for spec in profiles.values():
        for phase in PHASES:
            for step in spec[phase]:
                name = step["name"]
                if "http" in step:
                    step.setdefault("status", ERRORS.get(name, 200))
                if name in PUBLISH:
                    step["publish"] = PUBLISH[name]
    return profiles


def batches(steps):
    """签发、写入、失败及重试后立即取行和对象。读取与下一次写入共用客户端。"""
    batch = []
    for step in steps:
        batch.append(step)
        if step.get("rpc", [None])[0] == ISSUE or step.get("http", {}).get("method") in ("POST", "PUT"):
            yield batch
            batch = []
    if batch:
        yield batch
