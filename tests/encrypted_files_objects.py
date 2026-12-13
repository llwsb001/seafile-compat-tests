"""根据冻结库、独立计算的密文和原版调用窗口，逐项推导对象、提交与数据库。"""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
p = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_files_plan.py")))
keys = SimpleNamespace(**runpy.run_path(str(HERE / "library_keys_fixture.py")))
fx, cc, require = keys.fx, keys.cc, keys.require
sql, v1, target = fx.sql, fx.v1, fx.target


def path(kind, rid, oid):
    return f"{kind}/{rid}/{oid[:2]}/{oid[2:]}"


def file_data(size, blocks):
    return v1.fs_bytes({"block_ids": [b["id"] for b in blocks], "size": size, "type": 1, "version": 1})


def verify_file(file, size):
    require(file["size"] == size and file["sha256"] == sha256(p.sample(size)).hexdigest(), "来源明文摘要不符")
    for block, offset in zip(file["blocks"], range(0, size, p.BLOCK), strict=True):
        require(block["size"] == (min(p.BLOCK, size - offset) // 16 + 1) * 16
                and len(block["id"]) == 40 and len(block["sha256"]) == 64, "密文块长度或身份不符")
    oid = v1.sha1(file_data(size, file["blocks"])) if size else v1.ZERO
    require(file["id"] == oid, "分块顺序或文件 ID 不符")


class State:
    def __init__(self, api, root, db, symbols):
        self.rows, self.other, self.counters, self.objects = keys.state(api, root, db)
        self.symbols = symbols
        self.commits, self.entries, self.views = {}, {}, {}
        self.expected = {alias: {} for alias in p.ALIASES}
        self.indexed = {alias: [] for alias in p.ALIASES}
        for alias in p.ALIASES:
            rid = symbols[alias]
            head = target(self.rows, "Branch", rid)[3]
            obj = fx.commit(root, rid, head)
            require(obj["version"] == 1 and obj["enc_version"] == int(alias[1]), "样本库或加密版本不符")
            directory = json.loads(fx.object_data(root, rid, "fs", obj["root_id"]))
            entry, = directory["dirents"]
            require(entry["name"] == "sealed.txt", "缺少原始密文")
            self.commits[alias], self.entries[alias] = obj, {entry["name"]: entry}
            self.update_view(alias)

    def update_view(self, alias):
        obj, entries = self.commits[alias], self.entries[alias]
        self.views[alias] = {"repo": obj["repo_id"], "head": obj["commit_id"], "root": obj["root_id"],
                             "version": obj["enc_version"], "size": sum(e["size"] for e in entries.values()),
                             "count": len(entries)}

    def register(self, alias, requested, returned):
        for n, file in zip(requested, returned, strict=True):
            verify_file(file, n)
            require(self.expected[alias].setdefault(n, file) == file, "重启或接管改变了密文与明文对应关系")

    def store(self, delta, kind, rid, oid, digest):
        key = path(kind, rid, oid)
        if key in self.objects:
            require(self.objects[key] == digest, "已有对象摘要不符")
            return
        require(key in delta and delta[key]["sha256"] == digest, f"缺少或错误的 {kind} 对象")
        self.objects[key] = delta.pop(key)["sha256"]

    def fs(self, delta, rid, data):
        oid = v1.sha1(data)
        key = path("fs", rid, oid)
        if key not in self.objects:
            require(key in delta and delta[key]["fs"].encode() == data, "文件或目录对象原文不符")
            self.objects[key] = delta.pop(key)["sha256"]
        return oid

    def upload(self, step, added, rows, window):
        alias = step.alias
        rid = self.symbols[alias]
        delta = added.copy()
        for n in step.indexed:
            file = self.expected[alias][n]
            if file not in self.indexed[alias]:
                self.indexed[alias].append(file)
            for block in file["blocks"]:
                self.store(delta, "blocks", rid, block["id"], block["sha256"])
            if n:
                self.fs(delta, rid, file_data(n, file["blocks"]))
        result = self.publish(step, delta, rows, window) if step.output else None
        require(not delta, f"{step.label} 产生额外对象")
        return result

    def publish(self, step, delta, rows, window):
        alias = step.alias
        rid = self.symbols[alias]
        head = target(rows, "Branch", rid)[3]
        stamp = sql.in_window(target(rows, "RepoInfo", rid)[3], window)
        commit = delta.get(path("commits", rid, head))
        require(commit is not None, f"{step.label} 没有发布新提交")
        directory = delta[path("fs", rid, commit["root"])]["fs"]
        observed = {e["name"]: e for e in json.loads(directory)["dirents"]}
        entries = self.entries[alias]
        owner = self.symbols["owner"]
        for index, (name, size) in enumerate(zip(step.output, step.sizes, strict=True)):
            if name in step.output[index + 1:]:
                continue
            mtime = sql.in_window(observed[name]["mtime"], [window[0], stamp])
            entries[name] = {"name": name, "id": self.expected[alias][size]["id"], "size": size,
                             "mode": 0o100644, "modifier": owner, "mtime": mtime}
        ordered = [entries[k] for k in sorted(entries, reverse=True)]
        root = self.fs(delta, rid, v1.fs_bytes({"dirents": ordered, "type": 3, "version": 1}))
        previous = self.commits[alias]
        obj = dict(previous, root_id=root, creator_name=owner, ctime=stamp, parent_id=previous["commit_id"],
                   creator=v1.ZERO, description=step.description(), commit_id=head)
        data = json.dumps(obj, ensure_ascii=False).encode()
        require(v1.commit_id(data) == head, "提交 ID 复算不符")
        self.store(delta, "commits", rid, head, sha256(data).hexdigest())
        self.commits[alias] = obj
        self.update_view(alias)
        view = self.views[alias]
        target(self.rows, "Branch", rid)[3] = head
        target(self.rows, "RepoInfo", rid)[3] = stamp
        target(self.rows, "RepoSize", rid)[2:] = [view["size"], head]
        target(self.rows, "RepoFileCount", rid)[2] = view["count"]
        return dict(view, alias=alias, label=step.label, description=obj["description"],
                    parent=obj["parent_id"], ctime=stamp, event_ctime=None)

    def export(self, api, root, db):
        require(keys.state(api, root, db) == (self.rows, self.other, self.counters, self.objects),
                "停服后业务行、其它表、模式、自增计数或存储对象不符")
        return {"views": deepcopy(self.views), "files": deepcopy(self.indexed), "storage": api.storage_manifest(root),
                "rows_sha256": api.digest(self.rows), "other_sha256": self.other,
                "counters_sha256": api.digest(self.counters)}
