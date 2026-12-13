"""仅在隔离容器内校验原版客户端、派生结果和 v0 文件的实际块。"""

from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import sys
import time

import encrypted_files_probe as files
import v0_objects as v0
import v0_write_plan as plan
from read_rpc_matrix import MatrixError, canonical, client_for, require, sha


def describe(root, rid, size, readback, key, iv):
    body, blocks = plan.sample(size), []
    for chunk in plan.chunks(body):
        data = files.encrypt(2, chunk, key, iv)
        oid = sha1(data).hexdigest()
        if readback:
            disk = files.path(root, "blocks", rid, oid).read_bytes()
            require(disk == data and files.crypto.decrypt(2, disk, key, iv) == chunk, "密文块或解密内容不符")
        blocks.append({"id": oid, "size": len(data), "sha256": sha256(data).hexdigest()})
    fid = v0.file_id(blocks)
    if readback and size:
        require(files.path(root, "fs", rid, fid).read_bytes() == v0.file_data(size, blocks), "v0 文件原文不符")
    return {"id": fid, "size": size, "sha256": sha256(body).hexdigest(), "blocks": blocks}


def check_key(root, item, raw, text):
    require(list(raw) == ["ret"] and isinstance(raw["ret"], dict)
            and text == json.dumps(raw, separators=(",", ":")), "密钥响应格式不符")
    rid, pair = item["request"][1], raw["ret"]
    head = json.loads(files.path(root, "commits", rid, item["head"]).read_bytes())
    require(head["enc_version"] == 2 and head["repo_id"] == rid and "version" not in head, "库版本不符")
    # 只从已验证的原版首个空提交读取封装值，独立解封后核对本次实际解码的缓存结果。
    spec = {"repo": rid, "version": 2}
    safe = files.crypto.keys(spec, pair, {rid: {"random-key": head["key"]}}, item["password"])
    checked = [describe(root, rid, n, n in item["readback"], bytes.fromhex(pair["key"]), bytes.fromhex(pair["iv"]))
               for n in item["sizes"]]
    return {"ret": safe}, checked


def changes(root, previous):
    observed = {p.relative_to(root).as_posix(): files.identity.digest(p) for p in root.rglob("*") if p.is_file()}
    require(previous.items() <= observed.items(), "已有对象被删除或改写")
    return {name: {"sha256": digest} for name, digest in observed.items() if name not in previous}


def run(payload):
    files.identity.run({**payload["identity"], "requests": [], "queries": {}})
    root = Path(os.environ["SEAFILE_DATA_DIR"]) / "storage"
    pid, staging = payload["identity"]["pid"], Path(plan.SOURCE)
    staging.mkdir(exist_ok=True)
    require(not any(staging.iterdir()), "来源目录不为空")
    for i, size in enumerate(payload["inputs"]):
        if size is not None:
            (staging / str(i)).write_bytes(plan.sample(size))
    sources = {p.name: files.identity.digest(p) for p in staging.iterdir()}
    before, calls, client = files.scratch(), [], client_for(pid)
    for item in payload["batch"]:
        request = item["request"]
        start = int(time.time())
        if request[0] == plan.MULTI:
            require(not hasattr(client, plan.MULTI), "批量方法出现原版 Python 包装")
            text, typed = client.call_remote_func_sync(json.dumps(request)), None
        else:
            text, raw, typed = files.crypto.call(client, request)
        end = int(time.time())
        require(client.calls == len(calls) + 1 and client.peer == pid
                and canonical(client.request) == canonical(request), "实际请求、进程或调用次数不符")
        checked = None
        if request[0] == files.plan.GET:
            typed, checked = check_key(root, item, raw, text)
            text = json.dumps(typed, separators=(",", ":"))
        calls.append({"text": text, "typed": typed, "request": sha(canonical(client.request)),
                      "window": [start, end], "files": checked})
    require(sources == {p.name: files.identity.digest(p) for p in staging.iterdir()}
            and before == files.scratch(), "来源变化或遗留临时文件")
    for name in sources:
        (staging / name).unlink()
    return {"calls": calls, "added": changes(root, payload["files"]), "sources": sources}


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
