"""独立推导加密库的提交、存储、分支、统计、自增计数和同步令牌变化。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import runpy
import secrets
from types import SimpleNamespace
from uuid import uuid4
import zlib

HERE = Path(__file__).resolve().parent
p = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_library_plan.py")))
base = SimpleNamespace(**runpy.run_path(str(HERE / "virtual_create_fixture.py")))
sql, fx, v1, cc = base.sql, base.fx, base.v1, base.cc
target, require = fx.target, fx.require


def hex_field(value, size):
    require(isinstance(value, str) and len(value) == size and re.fullmatch("[0-9a-f]+", value),
            "加密字段长度或编码不符")
    return value


def path(kind, rid, oid):
    hex_field(oid, 40)
    return f"{kind}/{rid}/{oid[:2]}/{oid[2:]}"


def take(added, kind, rid, oid):
    key = path(kind, rid, oid)
    require(key in added, "缺少预期对象")
    data = bytes.fromhex(added.pop(key))
    if kind == "fs":
        data = zlib.decompress(data)
    require(oid == (v1.commit_id(data) if kind == "commits" else v1.sha1(data)), "对象 ID 复算失败")
    return data


def crypto(alias, method, args, obj, previous, symbols):
    version = p.VERSIONS[alias]
    if not version:
        return {}
    algo, params = p.HASH.get(alias, (None, None))
    if method == p.UPGRADE:
        algo, params = args[-2:]
    elif previous:
        algo, params = previous.get("pwd_hash_algo"), previous.get("pwd_hash_params")
    expected = {"encrypted": "true", "enc_version": version}
    if not algo:
        expected["magic"] = hex_field(obj.get("magic"), 64)
    expected["key"] = hex_field(obj.get("key"), 96)
    if version >= 3:
        expected["salt"] = hex_field(obj.get("salt"), 64)
    if algo:
        expected.update(pwd_hash=hex_field(obj.get("pwd_hash"), 64), pwd_hash_algo=algo, pwd_hash_params=params)
    if method == p.EXPLICIT:
        require([expected[k] for k in ("magic", "key", "salt")] == [symbols[k] for k in ("magic", "wrapped", "salt")],
                "显式材料未原样入库")
    if previous:
        require(previous.get("salt") == expected.get("salt"), "后继提交意外更换盐")
        require((previous["key"] != expected["key"]) == (method == p.CHANGE), "包裹密钥变化不符")
        old = previous.get("magic", previous.get("pwd_hash"))
        new = expected.get("magic", expected.get("pwd_hash"))
        require((old != new) == (method in (p.CHANGE, p.UPGRADE)), "口令校验字段变化不符")
    return expected


def seed_tokens(root, db, state):
    # 有设备、无设备和无关库各一条。仅在造数进程停止后写入，不与核心并发写。
    statements = []
    for alias, user, paired in (("legacy", p.OWNER, True), ("legacy", p.OTHER, False), ("plain", p.OWNER, True)):
        token = secrets.token_hex(20)
        state.tokens[alias].append(token)
        tables = {"RepoUserToken": [state.symbols[alias], user, token]}
        if paired:
            tables["RepoTokenPeerInfo"] = [token, secrets.token_hex(20), "127.0.0.1", "fixture", 1, "1.0"]
        for table, params in tables.items():
            sql.insert(state.rows, state.counters, table, *params)
            columns = base.first.TABLES[table]
            placeholders = ",".join("?" for _ in params)
            statements.append({"sql": f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", "params": params})
    cc.seed_rows(root, db, {"seed": statements})


class State:
    def __init__(self, api, root, db):
        self.rows, self.other, self.counters = sql.stopped(api, root, db)
        self.files = base.files(api, root)
        self.symbols = {k: secrets.token_hex(16) for k in ("old", "new", "wrong")}
        self.symbols["explicit"] = str(uuid4())
        self.commits, self.keys, self.views = {}, {}, {}
        self.entries, self.block = [], None
        self.tokens = {"legacy": [], "plain": []}
        self.random = set()

    def token_counts(self):
        users = {r[3] for r in self.rows["RepoUserToken"]}
        peers = {r[1] for r in self.rows["RepoTokenPeerInfo"]}
        legacy, control = set(self.tokens["legacy"]), set(self.tokens["plain"])
        return {"legacy": len(legacy & users), "peer": len(legacy & peers), "control": len(control & users & peers)}

    def file(self, added, rid, root, leaf, window):
        data = take(added, "fs", rid, root)
        entry = next(row for row in json.loads(data)["dirents"] if row["name"] == leaf)
        if not self.entries:
            file_data = take(added, "fs", rid, entry["id"])
            block, = json.loads(file_data)["block_ids"]
            ciphertext = take(added, "blocks", rid, block)
            expected = {"block_ids": [block], "size": 69, "type": 1, "version": 1}
            require(len(ciphertext) == 80 and file_data == v1.fs_bytes(expected), "文件对象或密文长度不符")
            self.block = {"path": path("blocks", rid, block), "id": block}
            self.symbols["file"] = entry["id"]
        self.entries.append({"id": self.symbols["file"], "mode": 0o100644, "modifier": p.OWNER,
                             "mtime": sql.in_window(entry["mtime"], window), "name": leaf, "size": 69})
        self.entries.sort(key=lambda row: row["name"], reverse=True)
        require(data == v1.fs_bytes({"dirents": self.entries, "type": 3, "version": 1}), "目录原文不符")

    def update_rows(self, alias, method, view):
        rid, head, stamp = view["repo"], view["head"], view["ctime"]
        if method in (p.CREATE, p.EXPLICIT):
            for table, fields in {
                "Repo": [], "RepoOwner": [p.OWNER], "Branch": ["master", head], "RepoHead": ["master"],
                "RepoInfo": [alias, stamp, 1, int(bool(view["version"])), p.OWNER, 0, None],
            }.items():
                sql.insert(self.rows, self.counters, table, rid, *fields)
            return
        target(self.rows, "Branch", rid)[3] = head
        target(self.rows, "RepoInfo", rid)[3] = stamp
        if method == p.UPGRADE:
            tokens = {r[3] for r in self.rows["RepoUserToken"] if r[1] == rid}
            sql.remove(self.rows, "RepoUserToken", {rid})
            sql.remove(self.rows, "RepoTokenPeerInfo", tokens)
        if method == p.POST:
            if view["count"] == 1:
                sql.insert(self.rows, self.counters, "RepoSize", rid, 69, head)
                sql.insert(self.rows, self.counters, "RepoFileCount", rid, 1)
            else:
                target(self.rows, "RepoSize", rid)[2:] = [69 * view["count"], head]
                target(self.rows, "RepoFileCount", rid)[2] = view["count"]

    def write(self, item, call, rows, delta):
        alias, request = item["write"], item["request"]
        method, window = request[0], call["window"]
        if method == p.CREATE:
            generated = json.loads(call["text"])["ret"]
            base.check_id(generated)
            require(generated not in self.symbols.values(), "新库 ID 重复")
            self.symbols[alias] = generated
        rid = self.symbols[alias]
        head = target(rows, "Branch", rid)[3]
        added = delta.copy()
        data = take(added, "commits", rid, head)
        obj = json.loads(data)
        stamp = sql.in_window(obj["ctime"], window)
        previous = self.commits.get(alias, {})
        root, description = previous.get("root_id", v1.ZERO), "Created library"
        if method == p.POST:
            root = obj["root_id"]
            self.file(added, rid, root, request[4], [window[0], stamp])
            description = f'Added "{request[4]}"'
        elif method == p.CHANGE:
            description = "Changed library password"
        elif method == p.UPGRADE:
            description = "Changed library password hash algorithm"
        require(not added, "本次写入产生额外对象")
        fields = crypto(alias, method, request, obj, previous, self.symbols)
        expected = {
            "commit_id": head, "root_id": root, "repo_id": rid, "creator_name": p.OWNER,
            "creator": v1.ZERO, "description": description, "ctime": stamp, "parent_id": previous.get("commit_id"),
            "second_parent_id": None, "repo_name": alias, "repo_desc": p.DESC, "repo_category": None,
            **fields, "no_local_history": 1, "version": 1,
        }
        require(data == json.dumps(expected, ensure_ascii=False).encode(), "提交原文、父链或加密属性不符")
        if method == p.CREATE and alias not in ("plain", "legacy"):
            values = {rid, fields["key"], fields.get("magic", fields.get("pwd_hash"))}
            if "salt" in fields:
                values.add(fields["salt"])
            require(self.random.isdisjoint(values), "新库重复使用生成的随机字段")
            self.random.update(values)
        self.files.update({k: hashlib.sha256(bytes.fromhex(v)).hexdigest() for k, v in delta.items()})
        self.commits[alias] = expected
        view = {"repo": rid, "head": head, "parent": expected["parent_id"], "root": root,
                "version": p.VERSIONS[alias], "algo": fields.get("pwd_hash_algo"),
                "params": fields.get("pwd_hash_params"), "count": len(self.entries) if alias == "legacy" else 0}
        self.views[alias] = view
        write = dict(view, label=item["name"], ctime=stamp, event_ctime=None)
        self.update_rows(alias, method, write)
        return write

    def export(self, api, root, db):
        require(sql.stopped(api, root, db) == (self.rows, self.other, self.counters),
                "停服后业务行、其它表、模式或自增计数不符")
        require(base.files(api, root) == self.files, "停服后旧对象被覆盖或缺少新对象")
        return {"storage": base.share.data.storage(api, root), "views": deepcopy(self.views),
                "rows_sha256": api.digest(self.rows), "other_sha256": self.other,
                "counters_sha256": api.digest(self.counters), "tokens": self.token_counts()}
