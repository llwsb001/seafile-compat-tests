"""从加密库初始树逐项复算路径、提交、密文复用和统计。"""

from copy import deepcopy
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import zlib

HERE = Path(__file__).resolve().parent
plan = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_paths_plan.py")))
virtual, hist, paths, v1, p = plan.virtual, plan.history, plan.paths, plan.v1, plan.p
ALIAS, ORIGIN, VIEW = plan.ALIAS, plan.ORIGIN, plan.VIEW
fx, target, require, sql = virtual.fx, virtual.target, virtual.require, virtual.sql
model = virtual.lib.model


def unpack(data):
    decoder = zlib.decompressobj()
    raw = decoder.decompress(bytes.fromhex(data))
    require(decoder.eof and not decoder.unused_data, "FS 压缩流不完整或有尾部")
    return raw


class History(hist.History):
    """沿用普通库路径算法，只从原版造数的加密树起步。"""

    def __init__(self, state, root):
        self.repo = state.symbols[ALIAS]
        self.commits = [state.commits[ALIAS]]
        self.tree = {(): deepcopy(state.entries[ALIAS]), ("team",): deepcopy(state.payload)}
        self.entries = [self.tree[()]["sealed.txt"], self.tree[("team",)]["payload.txt"]]
        self.objects, self.versions = {}, {}
        for path in (root / "seafile-data/storage/fs" / self.repo).rglob("*"):
            if path.is_file():
                oid = path.parent.name + path.name
                self.store("fs", fx.object_data(root, self.repo, "fs", oid))
        self.remember("old")
        state.symbols.update(old=self.head, sealed=self.entries[0]["id"])
        require(self.size == 125 and self.entries[0]["size"] == 56, "历史文件明文长度不符")

    def timestamps(self, root, timed, added):
        # 仅采信本次调用窗口内的时间。目录字节和 ID 随后自下向上复算。
        stamps = []
        for path in timed:
            oid = root
            for name in path:
                key = model.path("fs", self.repo, oid)
                raw = unpack(added[key]) if key in added else self.objects[key]
                entry, = [row for row in json.loads(raw)["dirents"] if row["name"] == name]
                oid = entry["id"]
            stamps.append(entry["mtime"])
        return stamps

    def change_password(self, obj, stamp):
        previous = self.commits[-1]
        # 与建库夹具中的 legacy 一样是格式 4，以当前提交中的算法与盐为准。
        fields = model.crypto("legacy", p.CHANGE, [], obj, previous, {})
        self.append_commit(SimpleNamespace(user=p.OWNER), previous["root_id"], "Changed library password", stamp)
        self.commits[-1].update(fields)
        self.store("commits", json.dumps(self.commits[-1], ensure_ascii=False).encode())

    def continue_writing(self, obj, window, stamp, added):
        # 接管后以同一份 69 字节样本另写一个文件，必须复用相同密文和文件对象。
        name = "continued.txt"
        mtime, = self.timestamps(obj["root_id"], [(name,)], added)
        entry = dict(self.tree[("team",)]["payload.txt"], name=name, mtime=sql.in_window(mtime, [window[0], stamp]))
        self.tree[()][name] = entry
        self.entries.append(entry)
        root = self.directory(paths.ordered(self.tree[()]))
        self.append_commit(SimpleNamespace(user=p.OWNER), root, 'Added "continued.txt"', stamp)

    def apply(self, state, step, window, rows, delta):
        added = state.receive(delta)
        before = set(self.objects)
        if step.publishes:
            head = target(rows, "Branch", self.repo)[3]
            obj = json.loads(bytes.fromhex(added[model.path("commits", self.repo, head)]))
            stamp = sql.in_window(obj["ctime"], window)
            if step.method == p.CHANGE:
                self.change_password(obj, stamp)
            elif step.method == p.POST:
                self.continue_writing(obj, window, stamp, added)
            else:
                _, timed = self.plan_tree(step)
                stamps = self.timestamps(obj["root_id"], timed, added)
                self.append_path(step, window, stamp, stamps, added)
            require(head == self.head, f"{step.name} 提交 ID 不符")
            target(state.rows, "Branch", self.repo)[3] = head
            target(state.rows, "RepoInfo", self.repo)[3] = stamp
        require(added.keys() == self.objects.keys() - before, f"{step.name} 增量对象不符")
        for key, data in added.items():
            raw = unpack(data) if key.startswith("fs/") else bytes.fromhex(data)
            require(self.objects[key] == raw, f"{step.name} 提交父链、加密字段或目录字节不符")
        if step.scheduled:
            target(state.rows, "RepoSize", self.repo)[2:] = [self.size, self.head]
            target(state.rows, "RepoFileCount", self.repo)[2] = len(self.entries)
        if not step.publishes:
            return None
        latest = state.commits[ALIAS] = self.commits[-1]
        view = state.origins[ALIAS] = virtual.model.summary(latest, self.size, len(self.entries))
        if "team" in self.tree[()]:
            view.update(team=self.tree[()]["team"]["id"])
        return dict(view, label=step.name, alias=ALIAS, description=latest["description"], ctime=stamp,
                    parent=latest["parent_id"], creator=p.OWNER, event_ctime=None)


def merge_view(state, window, end, rows, delta):
    """视图中增加空文件。来源树只多一个条目，不能向虚拟库自身写入 FS。"""
    added = state.receive(delta)
    source = state.symbols[ORIGIN]
    direct = state.commit(VIEW, rows, added, 'Added "pending"', window)
    data = model.take(added, "fs", source, direct["root"])
    entry, = json.loads(data)["dirents"]
    stamp = sql.in_window(entry["mtime"], [window[0], direct["ctime"]])
    expected = {"id": v1.ZERO, "mtime": stamp, "mode": 0o100644, "name": "pending", "modifier": p.OWNER, "size": 0}
    require(data == v1.fs_bytes({"dirents": [expected], "type": 3, "version": 1}), "空文件目录项不符")
    parent = state.commit(ORIGIN, rows, added, 'Added or modified "pending".\n', [direct["ctime"], end])
    virtual.model.tree(added, source, parent["root"], state.entries[ORIGIN], "team",
                       [direct["ctime"], parent["ctime"]], child=direct["root"])
    require(not added, "空文件回写产生多余对象")
    state.views[VIEW]["base"] = parent["head"]
    target(state.rows, "VirtualRepo", state.symbols[VIEW])[4] = parent["head"]
    state.origins[ORIGIN]["team"] = direct["root"]
    for write, view in ((direct, state.views[VIEW]), (parent, state.origins[ORIGIN])):
        view["file_count"] += 1
        write.update(view, label="view-empty-write" if write is direct else "writeback", event_ctime=None)
        target(state.rows, "RepoSize", view["repo"])[3] = view["head"]
        target(state.rows, "RepoFileCount", view["repo"])[2] = view["file_count"]
    return direct, parent
