"""用冻结密文、独立计算的块和传输前的树推导每次转存、残留和提交。"""

from hashlib import sha256
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
files = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_files_fixture.py")))
model, p, fx, require = files.model, files.p, files.fx, files.require
target, sql, v1, path = model.target, model.sql, model.v1, model.path
PLAIN = "plain"
ALIASES = (PLAIN, *p.ALIASES)
# 仅创建合成数据。None 表示目录，0 是空文件。
SEED = (
    (PLAIN, "/", "small.bin", 16),
    (PLAIN, "/", "wide.bin", p.LARGE),
    (PLAIN, "/", "extra.bin", 15),
    (PLAIN, "/", "tree", None),
    (PLAIN, "/tree", "leaf.bin", 17),
    (PLAIN, "/tree", "empty.txt", 0),
    ("v1", "/", "seed.bin", 33),
)


def plain_file(size):
    data = p.sample(size)
    chunks = [data[i:i + p.BLOCK] for i in range(0, size, p.BLOCK)]
    blocks = [dict(id=v1.sha1(b), size=len(b), sha256=sha256(b).hexdigest()) for b in chunks]
    return dict(id=v1.sha1(model.file_data(size, blocks)) if size else v1.ZERO,
                size=size, sha256=sha256(data).hexdigest(), blocks=blocks)


def leaves(entries, trees, prefix=""):
    for entry in entries.values():
        name = prefix + "/" + entry["name"]
        if "size" in entry:
            yield name, entry
        else:
            yield from leaves(trees[entry["id"]], trees, name)


class State(model.State):
    def __init__(self, api, root, db, symbols):
        super().__init__(api, root, db, symbols)
        rid = symbols[PLAIN]
        head = target(self.rows, "Branch", rid)[3]
        obj = fx.commit(root, rid, head)
        require(obj["root_id"] == v1.ZERO and "encrypted" not in obj and obj["version"] == 1,
                "冻结的普通库不是空库")
        self.commits[PLAIN], self.entries[PLAIN] = obj, {}
        self.expected[PLAIN] = {n: plain_file(n) for _, _, _, n in SEED if n is not None}
        self.indexed[PLAIN] = []
        self.trees, self.unchecked = {v1.ZERO: {}}, {}
        self.deleted = {alias: set() for alias in ALIASES}
        self.refresh(PLAIN)

    def refresh(self, alias):
        obj = self.commits[alias]
        sizes = [e["size"] for _, e in leaves(self.entries[alias], self.trees)]
        self.views[alias] = dict(repo=obj["repo_id"], head=obj["commit_id"], root=obj["root_id"],
                                 version=obj.get("enc_version", 0), size=sum(sizes), count=len(sizes))

    def receive(self, added):
        require(not self.unchecked and self.objects.keys().isdisjoint(added), "上次增量未核销或旧对象被改写")
        self.unchecked = added.copy()

    def directory(self, alias, entries):
        if not entries:
            return v1.ZERO
        data = v1.fs_bytes(dict(dirents=[entries[n] for n in sorted(entries, reverse=True)], type=3, version=1))
        oid = self.fs(self.unchecked, self.symbols[alias], data)
        self.trees[oid] = entries.copy()
        return oid

    def materialize(self, alias, size, *, upload=False):
        rid, file = self.symbols[alias], self.expected[alias][size]
        for block in file["blocks"]:
            self.store(self.unchecked, "blocks", rid, block["id"], block["sha256"])
        # POST 的空文件是全零 ID，跨库复制会实际保存一份空文件 JSON。
        oid = v1.ZERO if upload and not size else self.fs(self.unchecked, rid, model.file_data(size, file["blocks"]))
        item = dict(file, id=oid)
        if item not in self.indexed[alias]:
            self.indexed[alias].append(item)
        return oid

    def publish(self, alias, rows, desc, window, actor, *, schedule=True):
        rid = self.symbols[alias]
        head = target(rows, "Branch", rid)[3]
        stamp = sql.in_window(target(rows, "RepoInfo", rid)[3], window)
        previous = self.commits[alias]
        root = self.directory(alias, self.entries[alias])
        obj = dict(previous, commit_id=head, root_id=root, parent_id=previous["commit_id"], ctime=stamp,
                   creator_name=actor, creator=v1.ZERO, description=desc)
        data = json.dumps(obj, ensure_ascii=False).encode()
        require(head == v1.commit_id(data) and path("commits", rid, head) in self.unchecked,
                f'{alias} 缺少新提交或复算不符 {desc}')
        self.store(self.unchecked, "commits", rid, head, sha256(data).hexdigest())
        self.commits[alias] = obj
        self.refresh(alias)
        view = self.views[alias]
        target(self.rows, "Branch", rid)[3] = head
        info = target(self.rows, "RepoInfo", rid)
        info[3], info[6] = stamp, actor
        if not schedule:
            # 原版 post_dir 只更新分支和 RepoInfo，统计头留在上一次文件写入。
            require(view["size"] == target(self.rows, "RepoSize", rid)[2], "建目录改变了库大小")
        elif not any(r[1] == rid for r in self.rows["RepoSize"]):
            require(alias == PLAIN and previous["root_id"] == v1.ZERO, "非首次写入缺少统计")
            sql.insert(self.rows, self.counters, "RepoSize", rid, view["size"], head)
            sql.insert(self.rows, self.counters, "RepoFileCount", rid, view["count"])
        else:
            target(self.rows, "RepoSize", rid)[2:] = [view["size"], head]
            target(self.rows, "RepoFileCount", rid)[2] = view["count"]
        return dict(view, alias=alias, creator=actor, ctime=stamp, parent=obj["parent_id"], description=desc)

    def seed(self, spec, added, rows, window):
        alias, parent, name, size = spec
        self.receive(added)
        rid, actor = self.symbols[alias], self.symbols["owner"]
        head = target(rows, "Branch", rid)[3]
        root_id = added[path("commits", rid, head)]["root"]

        def observed(oid, child):
            raw = added[path("fs", rid, oid)]["fs"]
            item, = [e for e in json.loads(raw)["dirents"] if e["name"] == child]
            sql.in_window(item["mtime"], window)
            return item

        root = self.entries[alias]
        if parent == "/":
            entries, item = root, observed(root_id, name)
        else:
            folder = observed(root_id, "tree")
            entries = self.trees[root["tree"]["id"]].copy()
            item = observed(folder["id"], name)
        if size is None:
            entry = dict(id=v1.ZERO, mode=0o40000, name=name, mtime=item["mtime"])
            desc = f'Added directory "{name}"'
        else:
            entry = dict(id=self.materialize(alias, size, upload=True), mode=0o100644, name=name,
                         mtime=item["mtime"], size=size, modifier=actor)
            desc = f'Added "{name}"'
        entries[name] = entry
        if parent != "/":
            root["tree"] = dict(root["tree"], id=self.directory(alias, entries), mtime=folder["mtime"])
        commit = self.publish(alias, rows, desc, window, actor, schedule=size is not None)
        require(not self.unchecked, f"{name} 造数出现额外对象")
        return commit

    def copy_entry(self, tx, entry, name):
        if "size" in entry:
            source = self.expected[tx.src][entry["size"]]
            require(entry["id"] == source["id"] or
                    (not entry["size"] and entry["id"] == v1.sha1(model.file_data(0, []))),
                    "来源条目与已校验的文件不符")
            oid = self.materialize(tx.dst, entry["size"])
            require(not entry["size"] or oid != entry["id"], "跨加密边界复用了原文件 ID")
            return dict(entry, id=oid, modifier=self.symbols[tx.user[1:]], name=name)
        items = self.trees[entry["id"]]
        children = {n: self.copy_entry(tx, child, n) for n, child in items.items()}
        return dict(entry, id=self.directory(tx.dst, children), name=name)

    def apply(self, tx, rows, window):
        source, dest = self.entries[tx.src], self.entries[tx.dst]
        if tx.reason:
            if tx.progress[0]:
                # 第二个文件尚未处理时取消，或所有文件写完但无法发布目录。
                self.copy_entry(tx, source[tx.sources[0]], tx.names[0])
            return []
        actor = self.symbols[tx.user[1:]]
        for old, name in zip(tx.sources, tx.names, strict=True):
            require(name not in dest, "目标路径重复")
            dest[name] = self.copy_entry(tx, source[old], name)
        name = tx.names[0]
        folder = "size" not in dest[name]
        suffix = f" and {len(tx.names)-1} more files" if len(tx.names) > 1 else ""
        action = "Added directory" if folder else "Added"
        commits = [self.publish(tx.dst, rows, f'{action} "{name}"{suffix}', window, actor)]
        if tx.move:
            for old in tx.sources:
                entry = source.pop(old)
                self.deleted[tx.src].update(n for n, _ in leaves({old: entry}, self.trees))
            action = "Removed directory" if folder else "Deleted"
            desc = f'{action} "{max(tx.sources)}"{suffix}'
            commits.append(self.publish(tx.src, rows, desc, [commits[0]["ctime"], window[1]], actor))
        return commits
