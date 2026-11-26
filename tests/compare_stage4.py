#!/usr/bin/env python3
"""Replay isolated SQLite stage-4 RPC cases on C and Go."""

import argparse
from contextlib import closing, ExitStack
from hashlib import sha1, sha256 as digest
import json
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import time

from compare_permissions import DATABASES, call_raw, load_scenarios, prepare, read_json, sha256
from compare_read_rpc import normalized_response, typed_response
from compare_share_writes import BASELINE_COMMIT, check, server, substitute
from verify_fixtures import commit_id, fs_id, load_json, object_path, read_object


SENSITIVE_FIELDS = {"password", "passwd", "password-hash", "pwd-hash", "key", "iv", "token"}


def normalize(value, aliases, time_fields, earliest, latest):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if key in time_fields:
                unit, marker = time_fields[key]
                if type(item) is not int or not earliest <= item // unit <= latest:
                    raise ValueError(f"{key} 不在回放时间范围内")
                result[key] = marker
            elif key.replace("_", "-") in SENSITIVE_FIELDS and isinstance(item, str) and item not in aliases:
                result[key] = {"length": len(item)}
            else:
                result[key] = normalize(item, aliases, time_fields, earliest, latest)
        return result
    if isinstance(value, list):
        return [normalize(item, aliases, time_fields, earliest, latest) for item in value]
    if isinstance(value, str):
        return aliases.get(value, value)
    return value


def inspect_database(root, queries):
    results = {}
    for name, query in queries.items():
        database = root / DATABASES[query.get("database", "seafile.db")]
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as connection:
            rows = connection.execute(query["sql"], query.get("params", []))
            results[name] = [list(row) for row in rows]
    return results


def seed_databases(root, statements):
    with ExitStack() as transactions:
        connections = {}
        for statement in statements:
            database = root / DATABASES[statement.get("database", "seafile.db")]
            if database not in connections:
                connection = transactions.enter_context(closing(sqlite3.connect(database.as_uri() + "?mode=rw", uri=True)))
                transactions.enter_context(connection)
                connections[database] = connection
            connections[database].execute(statement["sql"], statement.get("params", []))


def encryption_keys(response, version):
    key_info = response.get("ret")
    key_length = 32 if version == 1 else 64
    if not isinstance(key_info, dict):
        raise ValueError("派生密钥响应缺失")
    key, iv = key_info.get("key"), key_info.get("iv")
    if not isinstance(key, str) or len(key) != key_length or not isinstance(iv, str) or len(iv) != 32:
        raise ValueError("派生密钥或 IV 的长度不匹配")
    return key, iv


def decrypt_block(data, version, key, iv):
    cipher = {1: "aes-128-cbc", 2: "aes-256-cbc", 3: "aes-128-ecb", 4: "aes-256-cbc"}[version]
    cipher_key = key[:32] if version == 3 else key
    command = ["openssl", "enc", "-d", "-" + cipher, "-K", cipher_key]
    if version != 3:
        command.extend(("-iv", iv))
    try:
        result = subprocess.run(command, input=data, capture_output=True, timeout=5)
    except subprocess.TimeoutExpired:
        raise ValueError("合成样本解密超时") from None
    if result.returncode != 0:
        raise ValueError("合成样本解密失败")
    return result.stdout


def verify_decryption(root, spec, response):
    version = spec["version"]
    key, iv = encryption_keys(response, version)
    ciphertext = (root / "data" / spec["block"]).read_bytes()
    plaintext_sha256 = digest(decrypt_block(ciphertext, version, key, iv)).hexdigest()
    if plaintext_sha256 != spec["plaintext_sha256"]:
        raise ValueError("合成样本的明文 SHA-256 不匹配")
    return {
        "key_sha256": digest(key.encode("ascii")).hexdigest(),
        "iv_sha256": digest(iv.encode("ascii")).hexdigest(),
        "plaintext_sha256": plaintext_sha256,
    }


def restore_archive(fixtures, root, spec):
    archive = fixtures / spec["path"]
    if sha256(archive) != spec["sha256"]:
        raise ValueError(f"v5 归档 SHA-256 不匹配：{archive.name}")
    with tarfile.open(archive, "r:gz") as bundle:
        bundle.extractall(root, filter="data")


def capture(value, alias, symbols, aliases, pattern=None):
    if (not isinstance(value, str) or not value or alias in symbols or value in aliases
            or (pattern and not re.fullmatch(pattern, value))):
        raise ValueError(f"{alias} 无法作为唯一符号记录")
    symbols[alias] = value
    aliases[value] = "$" + alias


def capture_queries(rows, queries, symbols, aliases):
    for label, query in queries.items():
        if alias := query.get("capture"):
            if len(rows[label]) != 1 or len(rows[label][0]) != 1:
                raise ValueError(f"{label} 必须返回一个单元格")
            capture(rows[label][0][0], alias, symbols, aliases, query.get("capture_pattern"))


def inspect_commit(root, repo, store, oid, source_oid=None, source_path=None, parents=None):
    storage = root / "data/storage"
    for identifier in (repo, store):
        if not re.fullmatch(r"[0-9a-f-]{36}", identifier):
            raise ValueError("库 ID 格式错误")
    if not re.fullmatch(r"[0-9a-f]{40}", oid):
        raise ValueError("提交 ID 格式错误")
    def read_commit(owner, identifier):
        data, _ = read_object(object_path(storage, "commits", owner, identifier), "commits")
        obj = json.loads(data)
        check("提交对象 ID", identifier, commit_id(data))
        check("提交对象库 ID", owner, obj["repo_id"])
        return obj

    def read_directory(identifier):
        if not re.fullmatch(r"[0-9a-f]{40}", identifier):
            raise ValueError("目录 ID 格式错误")
        if identifier == "0" * 40:
            return []
        data, _ = read_object(object_path(storage, "fs", store, identifier), "fs")
        check("目录对象 ID", identifier, fs_id(data))
        return json.loads(data)["dirents"]

    commit = read_commit(repo, oid)
    if parents is not None:
        actual_parents = [commit[key] for key in ("parent_id", "second_parent_id")
                          if commit.get(key) is not None]
        check("提交的父提交", parents, actual_parents)
    root_id = commit["root_id"]
    if source_oid is not None:
        current_id = read_commit(store, source_oid)["root_id"]
        for name in source_path.strip("/").split("/"):
            entries = [entry for entry in read_directory(current_id)
                       if entry["name"] == name and entry["mode"] & 0o040000]
            if len(entries) != 1:
                raise ValueError(f"源库未找到唯一目录 {name}")
            current_id = entries[0]["id"]
        check("虚拟库与源库目录对象", current_id, root_id)
    return {
        "root_entries": [entry["name"] for entry in read_directory(root_id)],
        "description": commit["description"],
        "ctime": commit["ctime"],
    }


def inspect_file(root, repo, oid, path, sha256, *, response, encryption_version=None, verify_blocks=False):
    storage = root / "data/storage"
    directory = load_json(storage, "commits", repo, oid)["root_id"]
    names = path.strip("/").split("/")
    for index, name in enumerate(names):
        entries = load_json(storage, "fs", repo, directory)["dirents"]
        entry, = [entry for entry in entries if entry["name"] == name]
        directory = entry["id"]
        check("文件路径类型", index != len(names) - 1, bool(entry["mode"] & 0o040000))
    data, _ = read_object(object_path(storage, "fs", repo, directory), "fs")
    check("文件对象 ID", directory, fs_id(data))
    checksum = digest()
    size = 0
    blocks = json.loads(data)["block_ids"]
    if encryption_version is not None:
        key, iv = encryption_keys(response, encryption_version)
    for block in blocks:
        location = object_path(storage, "blocks", repo, block)
        if encryption_version is not None or verify_blocks:
            payload = location.read_bytes()
            check("块对象 ID", block, sha1(payload).hexdigest())
            if encryption_version is not None:
                payload = decrypt_block(payload, encryption_version, key, iv)
            checksum.update(payload)
            size += len(payload)
        else:
            with location.open("rb") as source:
                while chunk := source.read(65536):
                    checksum.update(chunk)
                    size += len(chunk)
    check("文件内容 SHA-256", sha256, checksum.hexdigest())
    check("文件内容长度", entry["size"], size)
    result = {"size": size, "sha256": checksum.hexdigest()}
    if verify_blocks:
        result["blocks"] = blocks
    return result


def replay_rpc(client, step):
    method, *params = step["request"]
    if step.get("raw_only"):
        return call_raw(client, step["request"]), None
    client.response = None
    typed = typed_response(client, step.get("python_method", method), params)
    if client.response is None:
        raise ValueError(f"{step['name']} 没有原始响应")
    return client.response, json.loads(normalized_response(typed))


def order_seahub_trash(response, separator):
    if response is None or not isinstance(response.get("ret"), list) or not response["ret"]:
        return response
    entries = response["ret"]
    # Seahub orders the visible page by delete time. Normalize ties by path
    # because the C RPC obtains its initial order from a hash table.
    def ordering(entry):
        return (-entry["delete" + separator + "time"],
                entry["basedir"] + entry["obj" + separator + "name"])
    return {**response, "ret": [*sorted(entries[:-1], key=ordering), entries[-1]]}


def replay(client, root, steps, symbols, aliases, earliest):
    if not steps:
        raise ValueError("场景没有声明 RPC 步骤")
    for item in steps:
        step = substitute({key: value for key, value in item.items() if key not in ("commits", "files")}, symbols)
        if seconds := step.get("wait_seconds"):
            time.sleep(seconds)
        if statements := step.get("seed"):
            seed_databases(root, statements)
        raw, typed = replay_rpc(client, step)
        if step.get("seahub_trash_order"):
            raw = order_seahub_trash(raw, "-")
            typed = order_seahub_trash(typed, "_")
        if terminal := step.get("wait_for_copy_task"):
            terminal = "successful" if terminal is True else terminal
            states = ("successful", "failed", "canceled")
            if terminal not in states:
                raise ValueError(f"{step['name']} 的复制任务终态无效")
            deadline = time.monotonic() + 8
            while not (raw.get("ret") or {}).get(terminal):
                state = raw.get("ret")
                if not state or any(state.get(status) for status in states) or time.monotonic() >= deadline:
                    raise ValueError(f"{step['name']} 的复制任务未到达 {terminal}：{state}")
                time.sleep(0.05)
                raw, typed = replay_rpc(client, step)
        for field in step.get("json_result_fields", []):
            for response in (raw, typed):
                result = response.get("ret") if response is not None else None
                if not isinstance(result, dict) or not isinstance(result.get(field), str):
                    raise ValueError(f"{step['name']} 缺少 JSON 字符串字段 {field}")
                result[field] = json.loads(result[field])
        if alias := step.get("capture"):
            value = raw.get("ret")
            if key := step.get("capture_key"):
                value = value[key]
            capture(value, alias, symbols, aliases, step.get("capture_pattern"))
        observed = {"name": step["name"], "raw": raw, "python": typed}
        if queries := step.get("inspect"):
            rows = inspect_database(root, queries)
            capture_queries(rows, queries, symbols, aliases)
            observed["sqlite"] = rows
        if commits := item.get("commits"):
            observed["commits"] = {
                label: inspect_commit(root, **substitute(spec, symbols)) for label, spec in commits.items()
            }
        if files := item.get("files"):
            observed["files"] = {
                label: inspect_file(root, response=raw, **substitute(spec, symbols)) for label, spec in files.items()
            }
        if spec := step.get("decrypt"):
            observed["decryption"] = verify_decryption(root, spec, raw)
        time_fields = {name: (1, "<unix-seconds>") for name in step.get("time_fields", [])}
        time_fields.update({name: (1_000_000, "<unix-microseconds>")
                            for name in step.get("microsecond_fields", [])})
        yield normalize(observed, aliases, time_fields, earliest, int(time.time()))


def observe(binary, c_binary, root, profile, *, go, require_running=False):
    if config := profile.get("config_append"):
        with (root / "seafile.conf").open("a", encoding="utf-8") as settings:
            settings.write("\n" + config + "\n")
    symbols = profile.get("symbols", {}).copy()
    seed_databases(root, substitute(profile.get("seed", []), symbols))
    aliases = {}
    earliest = int(time.time())
    output = {}
    for phase in ("c_setup", "steps", "after_restart", "after_c_handoff"):
        if phase not in profile:
            continue
        use_go = go and phase in ("steps", "after_restart")
        start = binary if use_go else c_binary
        management = use_go and profile.get("management", False)
        writes = use_go and profile.get("share_writes", False)
        extra_args = ("--enable-management-rpcs",) if management else ()
        with server(start, root, writes=writes, extra_args=extra_args, require_running=require_running) as (client, _):
            output[phase] = list(replay(client, root, profile[phase], symbols, aliases, earliest))
    return output


def expected_for_go(baseline, profile):
    expected = {}
    differences = 0
    symbols = profile.get("symbols", {})
    for phase, responses in baseline.items():
        expected[phase] = []
        for step, response in zip(profile[phase], responses, strict=True):
            if "go_expected" not in step:
                expected[phase].append(response)
                continue
            override = substitute(step["go_expected"], symbols)
            if phase in ("c_setup", "after_c_handoff") or not override or override.keys() - {"raw", "python", "sqlite"}:
                raise ValueError(f"{step['name']} 的 go_expected 字段无效")
            expected[phase].append(response | override)
            differences += 1
    return expected, differences


def main(version="v5", description=__doc__):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("suite")
    parser.add_argument("baseline", type=Path)
    parser.add_argument("target_impl", choices=("c", "go"))
    parser.add_argument("target", type=Path, nargs="?")
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    try:
        socket.setdefaulttimeout(8)
        if args.record and args.suite == "all":
            parser.error("记录冻结响应时指定单个场景组")
        if args.target_impl == "go" and (args.target is None or args.record):
            parser.error("C 对 Go 需要待测 Go 二进制，冻结响应必须用 C 生成")
        baseline = args.baseline.resolve(strict=True)
        target_go = args.target_impl == "go"
        target = args.target.resolve(strict=True) if target_go else baseline
        fixtures = args.fixtures.resolve()
        manifest = read_json(fixtures / "manifest.json")
        v2 = fixtures.parent / "v2"
        if manifest["fixture"] != version or manifest["c_commit"] != BASELINE_COMMIT:
            raise ValueError(f"{version} 基线版本不匹配")
        if sha256(v2 / "manifest.json") != manifest["v2_manifest_sha256"]:
            raise ValueError("v2 清单 SHA-256 不匹配")
        paths = [fixtures / f"{args.suite}.json"]
        if args.suite == "all":
            paths = [p for p in sorted(fixtures.glob("*.json"))
                     if p.name != "manifest.json" and not p.name.endswith(".expected.json")]
        if not paths:
            raise ValueError("没有可运行的场景组")
        for path in paths:
            profiles = read_json(path)["profiles"]
            if not profiles:
                raise ValueError(f"{path.stem} 没有可运行的场景")
            expected = {} if args.record else read_json(path.with_suffix(".expected.json"))
            if not args.record and profiles.keys() != expected.keys():
                raise ValueError(f"{path.stem} 的配置组与冻结响应不一致")
            recorded = {}
            for name, profile in profiles.items():
                if not profile.get("steps"):
                    raise ValueError(f"{path.stem}/{name} 没有步骤")
                scenario, _ = load_scenarios(v2, profile["snapshot"])
                with TemporaryDirectory(prefix="sf-v5-", dir="/tmp") as directory:
                    root = Path(directory)
                    for role in ("baseline", "target"):
                        prepare(v2, scenario, root / role)
                        if archive := profile.get("archive"):
                            restore_archive(fixtures, root / role, archive)
                    old = observe(baseline, baseline, root / "baseline", profile, go=False)
                    compare_go = target_go and not profile.get("c_only", False)
                    new = observe(target if compare_go else baseline, baseline, root / "target", profile, go=compare_go)
                    if not args.record:
                        check(f"{name} 冻结响应与 C", expected[name], old)
                    expected_target, differences = expected_for_go(old, profile) if compare_go else (old, 0)
                    check(f"{name} 待测实例与预期", expected_target, new)
                    count = sum(map(len, new.values()))
                    implementation = "C/Go" if compare_go else "C/C"
                    result = f"通过，其中 {differences} 个步骤按 Go 单独校验" if differences else "零差异"
                    print(f"{path.stem}/{name}：{implementation} {count} 个步骤{result}")
                    recorded[name] = old
            if args.record:
                with args.record.open("x", encoding="utf-8") as output:
                    json.dump(recorded, output, ensure_ascii=False, indent=2)
                    output.write("\n")
        return 0
    except (KeyError, OSError, ValueError, sqlite3.Error, tarfile.TarError) as err:
        parser.exit(1, f"{version} 对拍失败：{err}\n")


if __name__ == "__main__":
    raise SystemExit(main())
