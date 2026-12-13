"""在原版隔离镜像内验证改密后封装、校验字段和两种密文，不返回明文。"""

import json
import sys

from encrypted_library_probe import verify_block
from encrypted_virtual_probe import verify_view
from library_keys_probe import decrypt, derive, keys
from read_rpc_matrix import canonical, require


def verify(spec):
    for item in spec["libraries"]:
        obj, password, material = item["commit"], item["password"], item["material"]
        require(verify_view(obj, password), "当前口令校验字段不符")
        salt = bytes.fromhex(obj["salt"])
        secret = decrypt(4, bytes.fromhex(obj["key"]), *derive(4, password.encode(), salt))
        require(len(secret) == 32 and derive(4, secret, salt) == (bytes.fromhex(material["key"]),
                                                                 bytes.fromhex(material["iv"])),
                "提交封装与此进程实际解锁结果不符")
        keys(item, material, {}, password)
    return verify_block(spec["block"]) == spec["payload_sha256"]


if __name__ == "__main__":
    try:
        print(canonical(verify(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(type(exc).__name__)
