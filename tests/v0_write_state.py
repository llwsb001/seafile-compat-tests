"""从已核实的首个空提交和固定输入推导 v0 对象增量、历史及 SQL。"""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
p = SimpleNamespace(**runpy.run_path(str(HERE / "v0_write_plan.py")))
v0 = SimpleNamespace(**runpy.run_path(str(HERE / "v0_objects.py")))
files = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_files_fixture.py")))
keys, fx, require = files.keys, files.fx, files.require
target, sql, v1 = fx.target, fx.sql, fx.v1
SIZES = tuple(dict.fromkeys(n for step in (*p.STEPS, *p.HANDOFF) for n in step.indexed))


def plain_file(size):
    body = p.sample(size)
    blocks = [dict(id=v1.sha1(data), size=len(data), sha256=sha256(data).hexdigest()) for data in p.chunks(body)]
    return dict(id=v0.file_id(blocks), size=size, sha256=sha256(body).hexdigest(), blocks=blocks)


def verify_encrypted(file, plain):
    require(file["size"] == plain["size"] and file["sha256"] == plain["sha256"]
            and file["id"] == v0.file_id(file["blocks"]), "密文文件 ID 或解密结果不符")
    for block, source in zip(file["blocks"], plain["blocks"], strict=True):
        require(block["size"] == (source["size"] // 16 + 1) * 16 and block["id"] != source["id"]
                and block["sha256"] != source["sha256"], "密文块边界、填充长度或摘要不符")


class State:
    store = files.model.State.store

    def __init__(self, api, root, db, symbols):
        self.rows, self.other, self.counters, self.objects = keys.state(api, root, db)
        self.symbols = symbols
        self.expected = {p.PLAIN: {n: plain_file(n) for n in SIZES}, p.SEALED: {}}
        require(self.expected[p.PLAIN][p.LARGE]["id"] == "b988c51624e5b84686824b4ec470ffaa467b702c",
                "阶段 1 的原版三块样本发生变化")
        self.indexed, self.views, self.history, self.trees = {}, {}, {}, {}
        for alias in p.ALIASES:
            rid = symbols[alias]
            head = target(self.rows, "Branch", rid)[3]
            obj = fx.commit(root, rid, head)
            require("version" not in obj and obj["parent_id"] is None and obj["root_id"] == v0.ZERO
                    and obj.get("enc_version", 0) == (2 if alias == p.SEALED else 0), "v0 空库引导不完整")
            self.indexed[alias], self.trees[alias] = [], {"/": {}}
            self.history[alias] = []
            self.remember(alias, obj, None)

    def remember(self, alias, obj, stats_head):
        sizes = [e["size"] for entries in self.trees[alias].values() for e in entries.values() if "size" in e]
        view = dict(repo=obj["repo_id"], head=obj["commit_id"], root=obj["root_id"], size=0, count=len(sizes),
                    logical_size=sum(sizes), version=0, enc_version=obj.get("enc_version", 0), stats_head=stats_head)
        self.views[alias] = view
        self.history[alias].append((obj, view))

    def register(self, sizes, checked):
        for n, file in zip(sizes, checked, strict=True):
            verify_encrypted(file, self.expected[p.PLAIN][n])
            require(self.expected[p.SEALED].setdefault(n, file) == file, "同库重启后密文或明文发生变化")

    def index(self, alias, n, delta):
        rid = self.symbols[alias]
        file = self.expected[alias][n]
        if file not in self.indexed[alias]:
            self.indexed[alias].append(file)
        for b in file["blocks"]:
            self.store(delta, "blocks", rid, b["id"], b["sha256"])
        if n:
            self.store(delta, "fs", rid, file["id"], sha256(v0.file_data(n, file["blocks"])).hexdigest())

    def rebuild(self, alias, step, delta):
        rid, trees = self.symbols[alias], self.trees[alias]
        parent, name = step.parent, step.names[0]
        entries = trees[parent]
        if step.method == p.DIR:
            trees[parent.rstrip("/") + "/" + name] = {}
            entries[name] = dict(id=v0.ZERO, mode=v0.DIR)
        elif step.method == p.RENAME:
            entries[step.names[1]] = entries.pop(name)
        elif step.method == p.DELETE:
            del entries[name]
        else:
            for child, n in zip(step.names, step.sizes or (0,), strict=True):
                oid = self.expected[alias][n]["id"] if n else v0.ZERO
                entries[child] = dict(id=oid, mode=v0.FILE, size=n)
        while True:
            oid, raw = v0.directory(trees[parent])
            if raw:
                self.store(delta, "fs", rid, oid, sha256(raw).hexdigest())
            if parent == "/":
                return oid
            ancestor, name = parent.rsplit("/", 1)
            parent = ancestor or "/"
            trees[parent][name]["id"] = oid

    def publish(self, alias, step, delta, rows, window):
        rid = self.symbols[alias]
        previous, old = self.history[alias][-1]
        stamp = sql.in_window(target(rows, "RepoInfo", rid)[3], window)
        root = self.rebuild(alias, step, delta)
        head = target(rows, "Branch", rid)[3]
        obj = dict(previous, commit_id=head, root_id=root, ctime=stamp, parent_id=old["head"],
                   creator_name=self.symbols["owner"], creator=v0.ZERO, description=step.description())
        data = json.dumps(obj, ensure_ascii=False).encode()
        require(head == v1.commit_id(data) and v0.path("commits", rid, head) in delta,
                f"{step.label} 提交 ID 或发布不符")
        self.store(delta, "commits", rid, head, sha256(data).hexdigest())
        self.remember(alias, obj, head if step.schedule else old["stats_head"])
        view = self.views[alias]
        target(self.rows, "Branch", rid)[3] = head
        target(self.rows, "RepoInfo", rid)[3:5] = [stamp, 0]
        # 原版 v0 目录项不保存长度。调度器仍更新文件数和统计头，容量留在 0。
        if step.schedule:
            if old["stats_head"] is None:
                sql.insert(self.rows, self.counters, "RepoSize", rid, 0, head)
                sql.insert(self.rows, self.counters, "RepoFileCount", rid, view["count"])
            else:
                target(self.rows, "RepoSize", rid)[3] = head
                target(self.rows, "RepoFileCount", rid)[2] = view["count"]
        return dict(view, alias=alias, label=step.label, description=obj["description"], parent=old["head"],
                    ctime=stamp, event_ctime=None, scheduled=step.schedule, immediate=rows == self.rows, window=window)

    def apply(self, alias, step, added, rows, window):
        delta = added.copy()
        for n in step.indexed:
            self.index(alias, n, delta)
        write = self.publish(alias, step, delta, rows, window) if step.publishes else None
        require(not delta, f"{alias} {step.label} 有额外的对象或失败残留")
        if not write:
            require(self.rows == rows, f"{alias} {step.label} 意外更改数据库")
        return write

    def export(self, api, root, db):
        require(keys.state(api, root, db) == (self.rows, self.other, self.counters, self.objects),
                "停服后业务行、其它表、模式、自增计数或存储对象不符")
        return {"views": deepcopy(self.views), "files": deepcopy(self.indexed), "storage": api.storage_manifest(root),
                "rows_sha256": api.digest(self.rows), "other_sha256": self.other,
                "counters_sha256": api.digest(self.counters)}
