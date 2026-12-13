"""在隔离进程内复算虚拟库校验字段并读取密文块。只回传是否匹配。"""

import ctypes as ct
import hashlib
import json
import sys

from encrypted_library_probe import verify_block
from library_keys_probe import FIXED_SALT, derive
from read_rpc_matrix import canonical, require


def verify_view(obj, password):
    data = (obj["repo_id"] + password).encode()
    version, algo = obj["enc_version"], obj.get("pwd_hash_algo")
    salt = FIXED_SALT if version == 2 else bytes.fromhex(obj["salt"])
    if not algo:
        expected, _ = derive(version, data, salt)
        return expected.hex() == obj["magic"]
    if algo == "pbkdf2_sha256":
        expected = hashlib.pbkdf2_hmac("sha256", data, salt.ljust(32, b"\0"), int(obj["pwd_hash_params"]), 32)
    else:
        require(algo == "argon2id" and obj["pwd_hash_params"] == "2,1024,2", "未知哈希算法或参数")
        out = ct.create_string_buffer(32)
        argon = ct.CDLL("libargon2.so.1")
        require(argon.argon2id_hash_raw(2, 1024, 2, data, ct.c_size_t(len(data)), salt, ct.c_size_t(len(salt)),
                                        out, ct.c_size_t(32)) == 0, "Argon2id 复算失败")
        expected = out.raw
    return expected.hex() == obj["pwd_hash"]


def run(spec):
    return (all(verify_view(obj, spec["password"]) for obj in spec["views"])
            and verify_block(spec["block"]) == spec["payload_sha256"])


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(type(exc).__name__)
