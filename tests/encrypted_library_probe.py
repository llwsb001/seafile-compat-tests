"""只在隔离镜像内处理自造的 v4 数据库，核对实际块与冻结样本。"""

from ctypes import CDLL, byref, c_int, c_void_p, create_string_buffer
import hashlib
import json
import os
from pathlib import Path
import sys

from read_rpc_matrix import canonical, require
from repo_trash_probe import run
from virtual_merge_probe import changes


def verify_block(spec):
    # OpenSSL 参数只经内存传递。既不把缓存内容放入命令行，也不返回解出的文件。
    path = Path(os.environ["SEAFILE_DATA_DIR"]) / "storage" / spec["path"]
    block = path.read_bytes()
    require(len(block) == 80 and hashlib.sha1(block).hexdigest() == spec["id"], "加密块大小或标识不符")
    lib = CDLL("libcrypto.so.3")
    lib.EVP_CIPHER_CTX_new.restype = c_void_p
    lib.EVP_aes_256_cbc.restype = c_void_p
    ctx = c_void_p(lib.EVP_CIPHER_CTX_new())
    require(ctx.value, "无法初始化块校验")
    try:
        cipher = c_void_p(lib.EVP_aes_256_cbc())
        key, iv = bytes.fromhex(spec["key"]), bytes.fromhex(spec["iv"])
        require(len(key) == 32 and len(iv) == 16 and lib.EVP_DecryptInit_ex(ctx, cipher, None, key, iv) == 1,
                "无法初始化 v4 解码")
        out = create_string_buffer(len(block) + 16)
        used, tail = c_int(), c_int()
        require(lib.EVP_DecryptUpdate(ctx, out, byref(used), block, len(block)) == 1
                and lib.EVP_DecryptFinal_ex(ctx, byref(out, used.value), byref(tail)) == 1,
                "v4 块解码失败")
        return hashlib.sha256(out.raw[:used.value + tail.value]).hexdigest()
    finally:
        lib.EVP_CIPHER_CTX_free(ctx)


def probe(payload):
    if "block" in payload:
        return verify_block(payload["block"])
    calls = run(payload)
    return {"calls": calls, "added": changes(payload["files"])["added"]}


if __name__ == "__main__":
    try:
        print(canonical(probe(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(type(exc).__name__)
