"""只在测试镜像内处理冻结样本与当轮生成值，输出不含密钥、密码或校验器。"""

import ctypes as ct
import hashlib
import json
import os
from pathlib import Path
import re
import sys

from ccnet_probe import call
from read_rpc_matrix import CLIENT, MatrixError, canonical, client_for, expected_decoded, require, sha

CRYPTO = ct.CDLL("libcrypto.so.3")
FIXED_SALT = bytes.fromhex("da9045c306c7cc26")
GENERATED = ["repo-id", "passwd", "enc-version", "magic", "random-key", "salt",
             "pwd-hash", "pwd-hash-algo", "pwd-hash-params"]


def pointer(name):
    factory = getattr(CRYPTO, name)
    factory.restype = ct.c_void_p
    return ct.c_void_p(factory())


def derive(version, data, salt):
    if version == 1:
        key, iv = ct.create_string_buffer(16), ct.create_string_buffer(16)
        length = CRYPTO.EVP_BytesToKey(pointer("EVP_aes_128_cbc"), pointer("EVP_sha1"), FIXED_SALT,
                                       data, len(data), 1 << 19, key, iv)
        require(length == 16, "v1 派生失败")
        return key.raw, iv.raw
    key = hashlib.pbkdf2_hmac("sha256", data, salt, 1000, 32)
    return key, hashlib.pbkdf2_hmac("sha256", key, salt, 10, 16)


def decrypt(version, ciphertext, key, iv):
    # 使用镜像中的 libcrypto，密钥、IV 和明文均不经过命令行或日志。
    cipher = {1: "aes_128_cbc", 2: "aes_256_cbc", 3: "aes_128_ecb", 4: "aes_256_cbc"}[version]
    ctx = pointer("EVP_CIPHER_CTX_new")
    require(ctx.value, "解密上下文创建失败")
    out = ct.create_string_buffer(len(ciphertext) + 16)
    size, last = ct.c_int(), ct.c_int()
    try:
        require(CRYPTO.EVP_DecryptInit_ex(ctx, pointer("EVP_" + cipher), None, key, iv) == 1
                and CRYPTO.EVP_DecryptUpdate(ctx, out, ct.byref(size), ciphertext, len(ciphertext)) == 1
                and CRYPTO.EVP_DecryptFinal_ex(ctx, ct.byref(out, size.value), ct.byref(last)) == 1, "样本解密失败")
        return out.raw[:size.value + last.value]
    finally:
        CRYPTO.EVP_CIPHER_CTX_free(ctx)


def hex_field(value, length):
    require(isinstance(value, str) and len(value) == length and re.fullmatch("[0-9a-f]+", value), "十六进制格式不符")
    return bytes.fromhex(value)


def generated(item, obj, password, seen):
    version, rid = item["version"], item["repo"]
    require(list(obj) == GENERATED and obj["repo-id"] == rid and obj["passwd"] == password
            and type(obj["enc-version"]) is int and obj["enc-version"] == version
            and all(obj[k] is None for k in GENERATED[6:]), "生成字段、顺序或回显不符")
    salt = hex_field(obj["salt"], 64) if version >= 3 else FIXED_SALT
    require(version >= 3 or obj["salt"] is None, "低版本盐不应设置")
    magic = hex_field(obj["magic"], 64)
    check, _ = derive(version, (rid + password).encode(), salt)
    # v1 的 EVP 仅写入 16 字节，C 转换了 32 字节。绝不保存未定义的尾部。
    require(magic[:len(check)] == check, "生成校验值与派生结果不符")
    wrapped = hex_field(obj["random-key"], 96)
    secret = decrypt(version, wrapped, *derive(version, password.encode(), salt))
    require(len(secret) == 32 and secret not in seen and (version < 3 or salt not in seen),
            "生成值长度不对或重复")
    seen.add(secret)
    if version >= 3:
        seen.add(salt)
    if version >= 2:
        return {k: obj[k] for k in ("magic", "random-key", "salt")}


def keys(item, obj, saved, password):
    require(list(obj) == ["key", "iv"], "密钥字段或顺序不符")
    spec = item.get("decrypt")
    version = spec["version"] if spec else item["version"]
    key = hex_field(obj["key"], 32 if version == 1 else 64)
    iv = hex_field(obj["iv"], 32)
    if spec:
        data = (Path(os.environ["SEAFILE_DATA_DIR"]) / spec["block"]).read_bytes()
        plain = hashlib.sha256(decrypt(version, data, key, iv)).hexdigest()
        require(plain == spec["plaintext_sha256"] and item["expected"]["decryption"] == {
            "key_sha256": sha(obj["key"]), "iv_sha256": sha(obj["iv"]), "plaintext_sha256": plain,
        }, "冻结样本的解密结果不符")
    else:
        material = saved[item["repo"]]
        salt = bytes.fromhex(material["salt"]) if version >= 3 else FIXED_SALT
        secret = decrypt(version, bytes.fromhex(material["random-key"]), *derive(version, password.encode(), salt))
        require(len(secret) == 32 and (key, iv) == derive(version, secret, salt), "新库派生结果不符")
    return {k: {"length": len(v)} for k, v in obj.items()}


def execute(client, item, saved, seen, password):
    request = item["request"]
    method = request[0]
    if method in ("seafile_create_enc_repo", "seafile_check_passwd") and "repo" in item:
        request = [saved[item["repo"]][v[1:]] if isinstance(v, str) and v.startswith("$") else v for v in request]
    text, raw, typed = call(client, request)
    require(text == json.dumps(raw, ensure_ascii=False, separators=(",", ":"), allow_nan=False),
            "响应原文格式不符")
    require(list(raw) == (["ret", "err_code", "err_msg"] if "err_code" in raw else ["ret"]), "顶层字段顺序不符")
    if item.get("generate") or item.get("decrypt") or item.get("derived"):
        # 这些步骤均期待成功。先核对实际原文及客户端，再脱敏，避免覆盖错误响应。
        require(list(raw) == ["ret"] and isinstance(raw["ret"], dict)
                and canonical(typed) == canonical(expected_decoded(method, raw)),
                "动态对象响应或原版客户端解码不符")
    if item.get("generate"):
        material = generated(item, raw["ret"], password, seen)
        if material:
            saved[item["repo"]] = material
        # 比较前逐值验证，替换所有随机字段和回显密码。
        raw = {"ret": {k: {"length": len(v)} if isinstance(v, str) and k != "repo-id" else v
                       for k, v in raw["ret"].items()}}
        typed = expected_decoded(method, raw)
    else:
        if item.get("decrypt") or item.get("derived"):
            raw = {"ret": keys(item, raw["ret"], saved, password)}
            typed = expected_decoded(method, raw)
        expected = item["expected"]
        require(canonical(raw) == canonical(expected["raw"]) and canonical(typed) == canonical(expected["python"]),
                "响应或真实解码与预期不符")
    return {"name": item["name"], "method": method, "frozen": item["frozen"],
            "request": item["request_id"], "raw": sha(canonical(raw)), "decoded": sha(canonical(typed)),
            "error": raw.get("err_code"), "decrypted": bool(item.get("decrypt")), "derived": bool(item.get("derived"))}


def run(payload):
    exe = Path("/proc") / str(payload["pid"]) / "exe"
    config = Path(os.environ["SEAFILE_CENTRAL_CONF_DIR"]) / "seafile.conf"
    require(os.readlink(exe) == payload["binary"] and hashlib.sha256(exe.read_bytes()).hexdigest() == payload["sha256"],
            "进程路径或摘要不符")
    require(config.read_text() == payload["config"] and
            hashlib.sha256(Path(CLIENT).read_bytes()).hexdigest() == payload["client_sha256"], "配置或原客户端不符")
    client = client_for(payload["pid"])
    saved, seen, records = {}, set(), []
    for group in payload["load"]:
        saved.update(json.loads(Path("/tmp", group + ".json").read_text()))
    for item in payload["batch"]:
        try:
            records.append(execute(client, item, saved, seen, payload["password"]))
        except Exception as exc:
            issue = str(exc) if isinstance(exc, MatrixError) else type(exc).__name__
            raise MatrixError(item["name"] + " " + issue) from None
    require(client.peer == payload["pid"] and client.calls == len(records), "连接对端或调用次数不符")
    if payload["save"]:
        path = Path("/tmp", payload["save"] + ".json")
        with os.fdopen(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as stream:
            json.dump({k: saved[k] for k in payload["export"]}, stream)
    return records


if __name__ == "__main__":
    try:
        print(canonical(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, MatrixError) else type(exc).__name__)
