"""v0 文件和目录的独立编码器，以及仅适用于停服后新建空库的测试引导。"""

from hashlib import sha1, sha256
import json
from pathlib import Path
import re
import runpy
from struct import pack
from types import SimpleNamespace
from uuid import UUID

HERE = Path(__file__).resolve().parent
ZERO = "0" * 40
DIR, FILE = 0o40000, 0o100644


def require(ok, message):
    if not ok:
        raise ValueError(message)


def path(kind, rid, oid):
    require(kind in ("blocks", "fs", "commits") and str(UUID(rid)) == rid
            and re.fullmatch("[0-9a-f]{40}", oid), "对象路径不符")
    return f"{kind}/{rid}/{oid[:2]}/{oid[2:]}"


def block_ids(blocks):
    ids = b"".join(bytes.fromhex(block["id"]) for block in blocks)
    require(all(re.fullmatch("[0-9a-f]{40}", b["id"]) for b in blocks), "块 ID 不符")
    return ids


def file_data(size, blocks):
    return pack(">IQ", 1, size) + block_ids(blocks)


def file_id(blocks):
    return sha1(block_ids(blocks)).hexdigest() if blocks else ZERO


def directory(entries):
    if not entries:
        return ZERO, b""
    raw, digest = bytearray(pack(">I", 3)), sha1()
    for name in sorted(entries, reverse=True):
        entry = entries[name]
        require(re.fullmatch("[0-9a-f]{40}", entry["id"]) and name and entry.get("name", name) == name,
                "目录项名称或 ID 不符")
        child, encoded, mode = entry["id"].encode(), name.encode(), entry["mode"]
        raw.extend(pack(">I40sI", mode, child, len(encoded)) + encoded)
        digest.update(child + encoded + pack("<I", mode))
    return digest.hexdigest(), bytes(raw)


def downgrade(root, rid, head):
    """仅移去原版新建库首个空提交的 version。不得触碰存量树或数据库记录。"""
    file = root.resolve() / "seafile-data/storage" / path("commits", rid, head)
    require(file.resolve() == file and file.is_file(), "空提交路径异常")
    original = file.read_bytes()
    obj = json.loads(original)
    require(obj["repo_id"] == rid and obj["commit_id"] == head and obj["parent_id"] is None
            and obj["second_parent_id"] is None and obj["root_id"] == ZERO and obj.pop("version") == 1
            and obj["description"] == "Created library", "只能引导原版新建的空库")
    raw = json.dumps(obj, ensure_ascii=False).encode()
    commit_id = runpy.run_path(str(HERE / "first_file_objects.py"))["commit_id"]
    require(commit_id(original) == commit_id(raw) == head, "引导前后的空提交 ID 不一致")
    file.write_bytes(raw)
    return obj


def create_empty(api, initial, db, output, programs, symbols, aliases, *, encrypted=()):
    """在还原的 v5 副本上由 C 新建空库，停服导出，向调用方填入库 ID，保留造数进程证据。"""
    keys = SimpleNamespace(**runpy.run_path(str(HERE / "library_keys_fixture.py")))
    fx = keys.fx
    require(aliases and len(set(aliases)) == len(aliases) and set(encrypted) <= set(aliases)
            and set(aliases).isdisjoint(symbols), "空库别名重复或加密集合错误")
    rows, other, counters, objects = keys.state(api, initial, db)
    cases = []
    with api.CServer(initial, db) as server:
        process = fx.identify(api, server, db, programs, True)
        identity = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
        for alias in aliases:
            password = "$password" if alias in encrypted else None
            request = ["seafile_create_repo", alias, "v0 fixture", "$owner", password, 2, None, None]
            resolved = keys.cc.substitute(request, symbols)
            call, = server.run(HERE / "repo_create_probe.py", {
                **identity, "requests": [resolved], "queries": {}, "client_sha256": fx.CLIENT_SHA256,
            })["calls"]
            rid = json.loads(call["text"])["ret"]
            require(str(UUID(rid)) == rid and UUID(rid).version == 4 and rid not in symbols.values()
                    and not any(row[1] == rid for row in rows["Repo"])
                    and call["request"] == api.digest(resolved) and call["typed"] == {"ret": rid}
                    and call["text"] == fx.first.compact({"ret": rid}), "原版建库响应不符")
            symbols[alias] = rid
            actual = fx.poll(server, db)
            head = fx.target(actual, "Branch", rid)[3]
            stamp = fx.sql.in_window(fx.target(actual, "RepoInfo", rid)[3], call["window"])
            for table, fields in {
                "Repo": [], "RepoOwner": [symbols["owner"]], "Branch": ["master", head], "RepoHead": ["master"],
                "RepoInfo": [alias, stamp, 1, int(alias in encrypted), symbols["owner"], 0, None],
            }.items():
                fx.sql.insert(rows, counters, table, rid, *fields)
            require(rows == actual, "原版新建空库的业务行或主键不符")
            cases.append({"phase": "c_setup", "name": "create-" + alias, "method": request[0],
                          "request": api.digest(request), "raw": sha256(call["text"].encode()).hexdigest(),
                          "decoded": api.digest(call["typed"]), "error": None})
        server.stop_and_export(output)
    for alias in aliases:
        rid = symbols[alias]
        head = fx.target(rows, "Branch", rid)[3]
        obj = downgrade(output, rid, head)
        require(obj["repo_name"] == alias and obj["repo_desc"] == "v0 fixture"
                and obj["creator_name"] == symbols["owner"] and obj["ctime"] == fx.target(rows, "RepoInfo", rid)[3]
                and obj.get("enc_version", 0) == (2 if alias in encrypted else 0), "空库属性不符")
        key = path("commits", rid, head)
        objects[key] = api.file_sha256(output / "seafile-data/storage" / key)
    require(keys.state(api, output, db) == (rows, other, counters, objects), "引导改变了预期外的业务行或对象")
    return {"process": process, "cases": cases}
