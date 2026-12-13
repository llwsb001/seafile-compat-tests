"""从造数输入独立推导两种存储格式、目录引用、块和逻辑字节数。"""

from hashlib import sha256
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
v0 = SimpleNamespace(**runpy.run_path(str(HERE / "v0_objects.py")))
base = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_transfer_fixture.py")))
m, cross, p, fx, require = base.model, base.cross, base.p, base.fx, base.require
target, sql, v1 = m.target, m.sql, m.v1
PLAIN, ENCRYPTED = "plain", "v2"
LEGACY, PEER = OLD = ("legacy", "peer")
ACTIVE = (*OLD, PLAIN, ENCRYPTED)
# 仅扩展本次 run_path 私有的表集，计入造数时设置的配额和 MySQL 自增计数。
for module in (fx, cross.fx):
    module.first.TABLES["UserQuota"] = "user,quota"

SEED = (
    (PLAIN, "/", "wide.bin", p.LARGE),
    (PLAIN, "/", "guard.bin", 16),
    (PLAIN, "/", "first.bin", 15),
    (PLAIN, "/", "zero", 0),
    (ENCRYPTED, "/", "fresh.bin", 16),
    (LEGACY, "/", "native.bin", 33),
    (LEGACY, "/", "tree", None),
    (LEGACY, "/tree", "中文 报告.txt", 17),
    (LEGACY, "/tree", "empty", 0),
    (PEER, "/", "peer.bin", 32),
)
# 冻结库用量 298。v0 计数有文件但 RepoSize 为零，跨库预检却要累计其文件对象中的字节数。
USAGE = 298 + p.LARGE + 16 + 15 + 16
QUOTA = USAGE + p.LARGE + 33


class State(m.State):
    def __init__(self, api, root, db, symbols):
        super().__init__(api, root, db, symbols)
        plain = {size: m.plain_file(size) for _, _, _, size in SEED if size is not None}
        self.expected[PLAIN] = plain
        for alias in OLD:
            rid = symbols[alias]
            obj = fx.commit(root, rid, target(self.rows, "Branch", rid)[3])
            require("version" not in obj and "encrypted" not in obj and obj["root_id"] == v0.ZERO,
                    "未从原版引导的空 v0 库开始")
            self.commits[alias], self.entries[alias] = obj, {}
            self.expected[alias], self.indexed[alias], self.deleted[alias] = plain, [], set()
        for alias in self.commits:
            self.refresh(alias)

    def export(self, api, root, db):
        report = super().export(api, root, db)
        # 父类已把停服后逐文件的实际摘要与 self.objects 整体核对。
        # 同一快照内传输保留来源 mtime，只排除含独立创建时间的提交。
        report["fs_blocks_sha256"] = api.digest(sorted(
            (path, digest) for path, digest in self.objects.items() if path.startswith(("fs/", "blocks/"))
        ))
        return report

    def refresh(self, alias):
        super().refresh(alias)
        view = self.views[alias]
        view.update(storage_version=self.commits[alias].get("version", 0), logical_size=view["size"])
        if alias in OLD:
            view["size"] = 0

    def directory(self, alias, entries):
        if alias not in OLD:
            return super().directory(alias, entries)
        oid, raw = v0.directory(entries)
        if entries:
            self.store(self.unchecked, "fs", self.symbols[alias], oid, sha256(raw).hexdigest())
            self.trees[oid] = entries.copy()
        return oid

    def legacy_file(self, alias, size, source_id=None):
        rid, file = self.symbols[alias], self.expected[alias][size]
        for block in file["blocks"]:
            self.store(self.unchecked, "blocks", rid, block["id"], block["sha256"])
        # seafile_to_v0_data 不重算 ID。跨库保留来源 ID，即便来自 v1 或重写了解密块。
        oid = v0.file_id(file["blocks"]) if source_id is None else source_id
        if size or source_id is not None:
            raw = v0.file_data(size, file["blocks"])
            self.store(self.unchecked, "fs", rid, oid, sha256(raw).hexdigest())
        item = dict(file, id=oid)
        if item not in self.indexed[alias]:
            self.indexed[alias].append(item)
        return oid

    def seed(self, spec, added, rows, window):
        alias, parent, name, size = spec
        if alias not in OLD:
            return super().seed(spec, added, rows, window)
        self.receive(added)
        root = self.entries[alias]
        children = root if parent == "/" else self.trees[root["tree"]["id"]].copy()
        if size is None:
            children[name] = dict(name=name, mode=v0.DIR, id=v0.ZERO, mtime=0)
            desc = f'Added directory "{name}"'
        else:
            children[name] = dict(name=name, mode=v0.FILE, id=self.legacy_file(alias, size), size=size, mtime=0)
            desc = f'Added "{name}"'
        if parent != "/":
            root["tree"] = dict(root["tree"], id=self.directory(alias, children))
        rid = self.symbols[alias]
        if self.commits[alias]["root_id"] == v0.ZERO:
            target(self.rows, "RepoInfo", rid)[4] = 0
            sql.insert(self.rows, self.counters, "RepoSize", rid, 0, target(rows, "Branch", rid)[3])
            sql.insert(self.rows, self.counters, "RepoFileCount", rid, 1)
        commit = self.publish(alias, rows, desc, window, self.symbols["owner"], schedule=size is not None)
        require(not self.unchecked, f"{name} 造数出现额外对象")
        return commit

    def copy_entry(self, tx, entry, name):
        item = dict(name=name, mode=entry["mode"], mtime=0 if tx.dst in OLD else entry["mtime"])
        if "size" not in entry:
            children = {n: self.copy_entry(tx, e, n) for n, e in self.trees[entry["id"]].items()}
            return dict(item, id=self.directory(tx.dst, children))
        size, source = entry["size"], entry["id"]
        require(any(f["size"] == size and f["id"] == source for f in self.indexed[tx.src]),
                "未核实来源文件和块")
        if tx.dst in OLD:
            oid = self.legacy_file(tx.dst, size, source)
        else:
            oid = self.materialize(tx.dst, size)
            item["modifier"] = self.symbols[tx.user[1:]]
        return dict(item, id=oid, size=size)

    def apply(self, tx, rows, window):
        if tx.src != tx.dst:
            if tx.replace:
                require(tx.move and tx.mode == "sync" and tx.names[0] in self.entries[tx.dst], "覆盖目标不符")
                del self.entries[tx.dst][tx.names[0]]
            return super().apply(tx, rows, window)
        alias, (old,), (name,) = tx.src, tx.sources, tx.renamed or tx.names
        root = self.entries[alias]
        parent = root if tx.path == "/" else self.trees[root["tree"]["id"]].copy()
        require(name not in parent and (not tx.renamed or tx.names[0] in parent), "同库重名目标不符")
        parent[name] = dict(root[old], name=name)
        if tx.path != "/":
            root["tree"] = dict(root["tree"], id=self.directory(alias, parent))
        desc = f'Added "{tx.names[0]}"'
        if tx.move:
            # 同库移动会保存插入后的中间根，删除来源后才生成一次提交。
            self.directory(alias, root)
            del root[old]
            self.deleted[alias].add("/" + old)
            desc = f'Moved "{old}"'
        return [self.publish(alias, rows, desc, window, self.symbols["owner"])]
