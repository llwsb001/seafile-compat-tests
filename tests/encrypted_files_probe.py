"""容器内调用原客户端。用已验证的缓存密钥独立计算密文，再对已落盘的每块解密。"""

import ctypes as ct
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import sys
import time
import zlib

import encrypted_files_plan as plan
import library_keys_probe as crypto
import repo_create_probe as identity
from read_rpc_matrix import MatrixError, canonical, client_for, require, sha


def encrypt(version, content, key, iv):
    mode = {1: "aes_128_cbc", 2: "aes_256_cbc", 3: "aes_128_ecb", 4: "aes_256_cbc"}[version]
    lib = crypto.CRYPTO
    ctx = crypto.pointer("EVP_CIPHER_CTX_new")
    require(ctx.value, "加密上下文创建失败")
    try:
        out = ct.create_string_buffer(len(content) + 16)
        size, tail = ct.c_int(), ct.c_int()
        require(lib.EVP_EncryptInit_ex(ctx, crypto.pointer("EVP_" + mode), None, key, iv) == 1
                and lib.EVP_EncryptUpdate(ctx, out, ct.byref(size), content, len(content)) == 1
                and lib.EVP_EncryptFinal_ex(ctx, ct.byref(out, size.value), ct.byref(tail)) == 1, "独立加密失败")
        return out.raw[:size.value + tail.value]
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def path(root, kind, rid, oid):
    return root / kind / rid / oid[:2] / oid[2:]


def describe(root, rid, size, readback, version, key, iv):
    body, blocks = plan.sample(size), []
    for i in range(0, size, plan.BLOCK):
        chunk = body[i:i + plan.BLOCK]
        encrypted = encrypt(version, chunk, key, iv)
        oid = sha1(encrypted).hexdigest()
        if readback:
            disk = path(root, "blocks", rid, oid).read_bytes()
            require(disk == encrypted and crypto.decrypt(version, disk, key, iv) == chunk, "密文或解出的块内容不符")
        blocks.append({"id": oid, "size": len(encrypted), "sha256": sha256(encrypted).hexdigest()})
    data = json.dumps({"block_ids": [b["id"] for b in blocks], "size": size, "type": 1, "version": 1}).encode()
    fid = sha1(data).hexdigest() if size else "0" * 40
    if readback and size:
        require(zlib.decompress(path(root, "fs", rid, fid).read_bytes()) == data, "文件对象原文与预期不符")
    return {"id": fid, "size": size, "sha256": sha256(body).hexdigest(), "blocks": blocks}


def key_check(root, item, raw, text):
    # 原始应答、真实客户端解码以及冻结密文解封均已核对后才替换动态值。
    require(list(raw) == ["ret"] and isinstance(raw["ret"], dict)
            and text == json.dumps(raw, separators=(",", ":")), "密钥返回格式不符")
    obj = raw["ret"]
    stable = {"ret": crypto.keys(item, obj, None, None)}
    results = [describe(root, item["request"][1], size, size in item["readback"],
                        item["decrypt"]["version"], bytes.fromhex(obj["key"]), bytes.fromhex(obj["iv"]))
               for size in item["sizes"]]
    return stable, results


def changes(root, files):
    added, seen = {}, set()
    for f in root.rglob("*"):
        if not f.is_file():
            continue
        k = f.relative_to(root).as_posix()
        seen.add(k)
        digest = identity.digest(f)
        if k in files:
            require(files[k] == digest, "旧对象被替换")
            continue
        added[k] = {"sha256": digest}
        if k.startswith("fs/"):
            added[k]["fs"] = zlib.decompress(f.read_bytes()).decode()
        if k.startswith("commits/"):
            added[k]["root"] = json.loads(f.read_bytes())["root_id"]
    require(files.keys() <= seen, "旧对象被删除")
    return added


def scratch():
    root = Path(os.environ["SEAFILE_DATA_DIR"]) / "tmpfiles"
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file())


def run(payload):
    identity.run({**payload["identity"], "requests": [], "queries": {}})
    pid = payload["identity"]["pid"]
    root = Path(os.environ["SEAFILE_DATA_DIR"]) / "storage"
    staging = Path(plan.SOURCE)
    staging.mkdir(exist_ok=True)
    require(not any(staging.iterdir()), "上次调用遗留了来源文件")
    for i, size in enumerate(payload["inputs"]):
        if size is not None:
            (staging / str(i)).write_bytes(plan.sample(size))
    sources = {p.name: identity.digest(p) for p in staging.iterdir()}
    before = scratch()
    calls, client = [], client_for(pid)
    for item in payload["batch"]:
        request = item["request"]
        start = int(time.time())
        if request[0] == plan.MULTI:
            require(not hasattr(client, plan.MULTI), "批量方法不应有原版 Python 包装")
            text, typed = client.call_remote_func_sync(json.dumps(request)), None
        else:
            text, raw, typed = crypto.call(client, request)
        end = int(time.time())
        require(client.calls == len(calls) + 1 and client.peer == pid
                and canonical(client.request) == canonical(request), "实际请求、进程或调用次数不符")
        files = None
        if "decrypt" in item:
            typed, files = key_check(root, item, raw, text)
            text = json.dumps(typed, separators=(",", ":"))
        calls.append({"text": text, "typed": typed, "request": sha(canonical(client.request)),
                      "window": [start, end], "files": files})
    require(sources == {p.name: identity.digest(p) for p in staging.iterdir()}
            and before == scratch(), "来源变化或残留临时文件")
    for name in sources:
        (staging / name).unlink()
    return {"calls": calls, "added": changes(root, payload["files"]), "sources": sources}


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
