"""按冻结来源、实际目录项和每条 RPC 推导提交原文、虚拟库映射、统计与共享行。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import zlib

HERE = Path(__file__).resolve().parent
plan = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_virtual_plan.py")))
keys = SimpleNamespace(**runpy.run_path(str(HERE / "library_keys_fixture.py")))
base, lib, p, require = plan.base, plan.lib, plan.p, plan.require
fx, sql, target, v1, model = base.fx, base.sql, base.target, base.v1, lib.model
take = model.take


def encryption(source, obj):
    version = source.get("enc_version", 0)
    fields = {"encrypted": "true", "enc_version": version}
    if not version:
        # 明文来源传非空口令时，C 仍写入这两个字段。
        return fields
    verifier = "pwd_hash" if source.get("pwd_hash_algo") else "magic"
    fields.update({k: v for k, v in source.items() if k in
                   ("magic", "key", "salt", "pwd_hash", "pwd_hash_algo", "pwd_hash_params")})
    fields[verifier] = model.hex_field(obj.get(verifier), 64)
    require(source[verifier] != fields[verifier], "虚拟库复用了来源校验字段")
    return fields


def tree(added, rid, oid, previous, leaf, window, *, child=None, file=None):
    data = take(added, "fs", rid, oid)
    entry, = [row for row in json.loads(data)["dirents"] if row["name"] == leaf]
    stamp = sql.in_window(entry["mtime"], window)
    expected = {"name": leaf, "id": child, "mode": 0o40000, "mtime": stamp}
    if file:
        expected.update(id=file, mode=0o100644, modifier=plan.OWNER, size=69)
    entries = {**previous, leaf: expected}
    ordered = [entries[name] for name in sorted(entries, reverse=True)]
    require(data == v1.fs_bytes({"dirents": ordered, "type": 3, "version": 1}), "目录字节、已有文件或子目录不符")
    return entries


def directory_entry(added, rid, root, leaf):
    data = zlib.decompress(bytes.fromhex(added[model.path("fs", rid, root)]))
    entry, = [e for e in json.loads(data)["dirents"] if e["name"] == leaf]
    return entry["id"]


def summary(commit, size, count):
    return {"repo": commit["repo_id"], "head": commit["commit_id"], "root": commit["root_id"],
            "version": commit.get("enc_version", 0), "algo": commit.get("pwd_hash_algo"),
            "params": commit.get("pwd_hash_params"), "size": size, "file_count": count}


def frozen_keys(profile):
    """每个来源的 v5 固定预期独立于待验进程，重复样本的两项摘要必须一致。"""
    expected = {}
    for alias in plan.ORIGINS:
        if alias == "plain":
            continue
        rid = profile.symbols[alias]
        checks = [i["expected"]["decryption"] for i in profile.steps["steps"]
                  if i.get("decrypt") and i["request"][:2] == [keys.GET, rid]]
        pairs = {(c["key_sha256"], c["iv_sha256"]) for c in checks}
        require(len(pairs) == 1, f"{alias} 冻结数据密钥预期缺失或冲突")
        expected[alias] = pairs.pop()
    return expected


class State:
    def __init__(self, api, root, db):
        self.rows, self.other, self.counters = sql.stopped(api, root, db)
        self.files = base.files(api, root)
        frozen = keys.plan(api)
        self.expected_keys = frozen_keys(frozen)
        self.symbols = {k: frozen.symbols[k] for k in (*plan.ORIGINS, "v1", "password", "wrong")}
        self.keys, self.commits, self.entries = {}, {}, {}
        self.views, self.origins, self.payload, self.block = {}, {}, {}, None
        for alias in plan.ORIGINS:
            rid = self.symbols[alias]
            head = target(self.rows, "Branch", rid)[3]
            commit = fx.commit(root, rid, head)
            require(target(self.rows, "RepoOwner", rid)[2] == plan.OWNER, "冻结库所有者不符")
            self.commits[alias] = commit
            initial = []
            if alias != "plain":
                initial = json.loads(fx.object_data(root, rid, "fs", commit["root_id"]))["dirents"]
                require(len(initial) == 1 and initial[0]["name"] == "sealed.txt"
                        and target(self.rows, "RepoSize", rid)[2] == initial[0]["size"]
                        and target(self.rows, "RepoFileCount", rid)[2] == 1, "冻结文件或统计不符")
            else:
                require(commit["root_id"] == v1.ZERO, "明文对照库非空")
            self.entries[alias] = {e["name"]: e for e in initial}
            self.origins[alias] = summary(commit, sum(e["size"] for e in initial), len(initial))

    def receive(self, additions):
        require(self.files.keys().isdisjoint(additions), "已有存储对象被覆盖")
        self.files.update({k: hashlib.sha256(bytes.fromhex(data)).hexdigest() for k, data in additions.items()})
        return additions.copy()

    def publish(self, item, request, call, observed, added):
        alias = item["capture"]
        source = plan.VIEWS[alias]
        origin = self.origins[source]
        parent = origin["repo"]
        path = plan.NESTED if alias == "nested" else plan.TEAM
        rid = json.loads(call["text"])["ret"]
        base.check_id(rid)
        require(rid not in self.symbols.values() and not any(r[1] == rid for r in self.rows["Repo"]), "新库 ID 重复")
        head = target(observed, "Branch", rid)[3]
        data = take(added, "commits", rid, head)
        obj = json.loads(data)
        stamp = sql.in_window(obj["ctime"], call["window"])
        name, desc = request[3:5] if request[0] == plan.CREATE else ("team", "team")
        root = v1.ZERO if alias == "nested" else origin["team"]
        expected = base.initial_commit(rid, root, name, desc, stamp)
        expected.pop("no_local_history")
        expected.pop("version")
        expected.update(encryption(self.commits[source], obj), no_local_history=1, version=1)
        require(data == json.dumps(expected).encode(), "虚拟库提交、加密参数或封装字段不符")
        self.commits[alias] = expected
        self.symbols[alias] = rid
        count = int(alias == "argon")
        size = count * 69
        self.views[alias] = {**summary(expected, size, count), "origin": parent, "path": path,
                             "base": origin["head"], "ctime": stamp}
        for table, values in {
            "VirtualRepo": [parent, path, origin["head"]], "Repo": [], "RepoOwner": [plan.OWNER],
            "RepoHead": ["master"], "Branch": ["master", head], "RepoSize": [size, head],
            "RepoFileCount": [count], "RepoInfo": [name, stamp, 1, 1, plan.OWNER, 0, None],
        }.items():
            sql.insert(self.rows, self.counters, table, rid, *values)

    def commit(self, alias, rows, added, description, window, *, grow=False):
        previous = self.commits[alias]
        rid = self.symbols[alias]
        head = target(rows, "Branch", rid)[3]
        data = take(added, "commits", rid, head)
        obj = json.loads(data)
        stamp = sql.in_window(obj["ctime"], window)
        expected = dict(previous, commit_id=head, parent_id=previous["commit_id"], ctime=stamp,
                        root_id=obj["root_id"], description=description, creator_name=plan.OWNER)
        require(data == json.dumps(expected, ensure_ascii=False).encode(), f"{alias} 后继提交、加密字段或父链不符")
        self.commits[alias] = expected
        view = self.views[alias] if alias in self.views else self.origins[alias]
        view.update(head=head, root=obj["root_id"])
        if alias in self.views:
            view["ctime"] = stamp
        target(self.rows, "Branch", rid)[3] = head
        target(self.rows, "RepoInfo", rid)[3] = stamp
        if grow:
            view["size"] += 69
            view["file_count"] += 1
            target(self.rows, "RepoSize", rid)[2:] = [view["size"], head]
            target(self.rows, "RepoFileCount", rid)[2] = view["file_count"]
        return {**view, "alias": alias, "ctime": stamp, "parent": previous["commit_id"], "creator": plan.OWNER,
                "description": description}

    def seed(self, item, request, call, rows, added):
        alias = item["write"]
        rid, window = self.symbols[alias], call["window"]
        post = request[0] == p.POST
        leaf = request[4] if post else request[3]
        desc = f'Added "{leaf}"' if post else f'Added directory "{leaf}"'
        commit = self.commit(alias, rows, added, desc, window, grow=post)
        root = commit["root"]
        team = directory_entry(added, rid, root, "team")
        self.origins[alias]["team"] = team
        top = tree(added, rid, root, self.entries[alias], "team", [window[0], commit["ctime"]], child=team)
        self.entries[alias] = top
        if leaf == "team":
            require(team == v1.ZERO, "原版初始子目录非空")
            return
        if not post:
            tree(added, rid, team, {}, "nested", window, child=v1.ZERO)
            return
        file_id = directory_entry(added, rid, team, leaf)
        self.payload = tree(added, rid, team, {}, leaf, window, file=file_id)
        data = take(added, "fs", rid, file_id)
        block, = json.loads(data)["block_ids"]
        require(data == v1.fs_bytes({"block_ids": [block], "size": 69, "type": 1, "version": 1})
                and len(take(added, "blocks", rid, block)) == 80, "原版密文块或文件对象不符")
        self.block = {"path": model.path("blocks", rid, block), "id": block}
        self.symbols.update(file=file_id, blocks=block + "\n")

    def handoff(self, rows, added, window, end):
        alias = plan.VIEWS["argon"]
        rid = self.symbols[alias]
        direct = self.commit("argon", rows, added, 'Added "next.txt"', window, grow=True)
        team = direct["root"]
        tree(added, rid, team, self.payload, plan.NEXT, window, file=self.symbols["file"])
        merged_window = [direct["ctime"], end]
        parent = self.commit(alias, rows, added, 'Added or modified "next.txt".\n', merged_window, grow=True)
        tree(added, rid, parent["root"], self.entries[alias], "team", merged_window, child=team)
        self.origins[alias]["team"] = team
        self.views["argon"]["base"] = parent["head"]
        target(self.rows, "VirtualRepo", self.symbols["argon"])[4] = parent["head"]
        return [dict(direct, base=parent["head"]), dict(parent, team=team)]

    def apply(self, item, request, call, rows, additions):
        added = self.receive(additions)
        if "capture" in item:
            self.publish(item, request, call, rows, added)
        elif request[0] == plan.STATUS:
            rid, status = request[1:]
            for repo in (rid, *(v["repo"] for v in self.views.values() if v["origin"] == rid)):
                target(self.rows, "RepoInfo", repo)[7] = status
        elif item.get("write"):
            self.seed(item, request, call, rows, added)
        if request[0] in plan.d.WRITES:
            plan.shares.change(self.rows, self.counters, request, item, self.symbols)
        require(not added, f"{item['name']} 产生多余对象")

    def export(self, api, root, db):
        require(sql.stopped(api, root, db) == (self.rows, self.other, self.counters),
                "停服后表、模式或自增计数不符")
        require(base.files(api, root) == self.files, "停服后存储对象或归属不符")
        return {"storage": base.share.data.storage(api, root), "views": deepcopy(self.views),
                "origins": deepcopy(self.origins), "rows_sha256": api.digest(self.rows),
                "other_sha256": self.other, "counters_sha256": api.digest(self.counters)}
