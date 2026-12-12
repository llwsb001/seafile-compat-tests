"""用初始目录树和写入请求推导提交、对象及数据库变化。只在停服副本读取磁盘。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path, PurePosixPath
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
create = SimpleNamespace(**runpy.run_path(str(HERE / "virtual_create_fixture.py")))
fx, sql, first, share = create.fx, create.sql, create.first, create.share
require, target, v1 = fx.require, fx.target, fx.v1
PATHS = {"doc": "/archive/item", "deep": "/archive/sibling/deeper", "empty": "/team/nested"}
RENAME, DELETE, MOVE = "seafile_rename_file", "seafile_del_file", "seafile_move_file"
TITLE = "v6 virtual source"
CHANGED = "Changed library name"


def initial_tree(root, repo, oid):
    tree = {}

    def load(parent, oid):
        if oid == v1.ZERO:
            return
        data = fx.object_data(root, repo, "fs", oid)
        entries = json.loads(data)["dirents"]
        require(data == v1.fs_bytes({"dirents": entries, "type": 3, "version": 1}), "造数目录原文不符")
        for entry in entries:
            path = parent / entry["name"]
            require(path not in tree and path.parent == parent, "造数路径重复或无效")
            tree[path] = entry
            if entry["mode"] == 0o40000:
                load(path, entry["id"])

    load(PurePosixPath("/"), oid)
    payload = tree.pop(PurePosixPath("/archive/item/payload.txt"))
    expected = {*PATHS.values(), "/archive", "/archive/sibling", "/plain", "/team"}
    require({str(p) for p in tree} == expected and all(d["mode"] == 0o40000 for d in tree.values()),
            "造数多层目录不符")
    data = fx.SAMPLE.read_bytes()
    require(payload == {"name": "payload.txt", "mode": 0o100644, "id": fx.FILE, "mtime": payload["mtime"],
                        "size": 69, "modifier": share.OWNER}
            and fx.object_data(root, repo, "fs", fx.FILE) == v1.fs_bytes(v1.file_object(data))
            and fx.object_data(root, repo, "blocks", v1.sha1(data)) == data, "造数文件、块或存储归属不符")
    tree[PurePosixPath("/archive/item/payload.txt")] = payload
    return tree


def validate_seed(seed, history, windows):
    rows, ids = seed.rows, seed.symbols
    origin = ids["origin"]
    parent = None
    for head, window in history:
        obj = fx.commit(seed.root, origin, head)
        sql.in_window(obj["ctime"], window)
        require(obj["parent_id"] == parent and obj["creator_name"] == share.OWNER and obj["version"] == 1
                and obj["repo_name"] == TITLE and obj["repo_desc"] == "compatibility fixture", "造数来源提交或父链不符")
        parent = head
    require(target(rows, "Branch", origin)[3] == head and obj["description"] == 'Added "payload.txt"',
            "造数来源 master 不符")
    seed.tree = initial_tree(seed.root, origin, obj["root_id"])
    seed.commits = {"origin": obj}
    for alias, path in PATHS.items():
        rid = ids[alias]
        title = PurePosixPath(path).name
        stamp = sql.in_window(target(rows, "RepoInfo", rid)[3], windows[alias])
        commit = create.initial_commit(rid, seed.tree[PurePosixPath(path)]["id"], title, title, stamp)
        require(target(rows, "VirtualRepo", rid)[2:] == [origin, path, head]
                and target(rows, "SharedRepo", rid)[2:] == [share.OWNER, share.READER, "r"]
                and target(rows, "RepoGroup", rid)[2:] == [2, share.OWNER, "rw"]
                and fx.object_data(seed.root, rid, "commits", commit["commit_id"]) == json.dumps(commit).encode(),
                f"{alias} 初始映射、授权或提交原文不符")
        seed.commits[alias] = commit
    for alias, commit in seed.commits.items():
        rid, oid = ids[alias], commit["commit_id"]
        count = int(alias in ("origin", "doc"))
        require(target(rows, "RepoOwner", rid)[2] == share.OWNER
                and target(rows, "Branch", rid)[2:] == ["master", oid]
                and target(rows, "RepoSize", rid)[2:] == [69 * count, oid]
                and target(rows, "RepoFileCount", rid)[2] == count
                and target(rows, "RepoInfo", rid)[2:] == [commit["repo_name"], commit["ctime"], 1, 0,
                                                         share.OWNER, 0, None], f"{alias} 造数统计、所有者或摘要不符")
    seed.info.update(origin=origin, head=head, root=obj["root_id"])


def remove_view(rows, keys, rid):
    # 原版保留 RepoFileCount 和已有对象，不进入普通库回收站。
    for table in ("Repo", "Branch", "RepoHead", "RepoOwner", "RepoSize", "RepoInfo", "SharedRepo",
                  "RepoGroup", "InnerPubRepo", "RepoValidSince", "RepoUserToken", "VirtualRepo"):
        sql.remove(rows, table, {rid})
    sql.insert(rows, keys, "GarbageRepos", rid)


def transition(before, after, actual, origin):
    """来源 master 和摘要必须即时发布。各异步任务提交前后，按行允许旧值或新值。"""
    require(actual.keys() == after.keys(), "缺少观测表")
    for table, entries in actual.items():
        old = {row[0]: row for row in before[table]}
        new = {row[0]: row for row in after[table]}
        seen = {row[0]: row for row in entries}
        require(len(seen) == len(entries), f"{table} 主键重复")
        for key in old.keys() | new.keys() | seen.keys():
            previous, expected = old.get(key), new.get(key)
            immediate = table in ("Branch", "RepoInfo") and expected and expected[1] == origin
            require(seen.get(key) == expected or (not immediate and seen.get(key) == previous),
                    f"{table} 即时业务行或主键不符")
    return actual == after


class State:
    def __init__(self, seed):
        self.ids, self.origin = seed.symbols, seed.symbols["origin"]
        self.rows, self.keys = deepcopy(seed.rows), seed.counters.copy()
        self.tree, self.commits = deepcopy(seed.tree), seed.commits.copy()
        self.paths, self.files = PATHS.copy(), seed.files.copy()
        self.added = {}

    def store(self, repo, kind, oid, data):
        key = f"{kind}/{repo}/{oid[:2]}/{oid[2:]}"
        require(self.added.setdefault(key, data) == data and key not in self.files, "意外的同 ID 对象覆盖")

    def rebuild(self):
        """从叶到根复算目录。保留同库移动时先插入、后删除生成的中间根。"""
        parents = {path.parent for path in self.tree} | {p for p, d in self.tree.items() if d["mode"] == 0o40000}
        for parent in sorted(parents, key=lambda p: len(p.parts), reverse=True):
            entries = [self.tree[p] for p in sorted(self.tree, reverse=True) if p.parent == parent]
            oid = v1.ZERO
            if entries:
                data = v1.fs_bytes({"dirents": entries, "type": 3, "version": 1})
                oid = v1.sha1(data)
                if f"fs/{self.origin}/{oid[:2]}/{oid[2:]}" not in self.files:
                    self.store(self.origin, "fs", oid, data)
            if parent == PurePosixPath("/"):
                return oid
            self.tree[parent]["id"] = oid

    def change_tree(self, old, new, times):
        src, dst = PurePosixPath(old), PurePosixPath(new) if new else None
        moving = dst and src.parent != dst.parent
        for path, entry in list(self.tree.items()):
            if path.is_relative_to(src) and dst:
                target_path = dst / path.relative_to(src)
                require(target_path not in self.tree, "改名或移动覆盖原路径")
                self.tree[target_path] = {**entry, "name": target_path.name}
        if moving:
            self.tree[dst.parent]["mtime"] = times[dst.parent.name]
            self.rebuild()
        for path in list(self.tree):
            if path.is_relative_to(src):
                del self.tree[path]
        if not dst or moving:
            self.tree[src.parent]["mtime"] = times[src.parent.name]
        return self.rebuild()

    def publish(self, alias, stamp, **changes):
        parent = self.commits[alias]
        obj = {**parent, "parent_id": parent["commit_id"], "ctime": stamp, **changes}
        oid = obj["commit_id"] = v1.commit_id(json.dumps(obj).encode())
        rid = self.ids[alias]
        self.store(rid, "commits", oid, json.dumps(obj).encode())
        target(self.rows, "Branch", rid)[3] = oid
        target(self.rows, "RepoInfo", rid)[2:4] = [obj["repo_name"], stamp]
        self.commits[alias] = obj
        return oid

    def apply(self, method, old, new, times, stamp, view_stamp):
        root = self.change_tree(old, new, times)
        action = {RENAME: "Renamed", DELETE: "Removed", MOVE: "Moved"}[method]
        desc = f'{action} directory "{PurePosixPath(old).name}"'
        head = self.publish("origin", stamp, root_id=root, description=desc)
        if method in (DELETE, MOVE):
            target(self.rows, "RepoSize", self.origin)[3] = head
        for alias, path in list(self.paths.items()):
            if path != old and not path.startswith(old + "/"):
                continue
            rid = self.ids[alias]
            if new is None:
                remove_view(self.rows, self.keys, rid)
                del self.paths[alias]
                continue
            self.paths[alias] = new + path[len(old):]
            target(self.rows, "VirtualRepo", rid)[3:] = [self.paths[alias], head]
            if path == old:
                self.publish(alias, view_stamp, repo_name=PurePosixPath(new).name, repo_desc=CHANGED,
                             description="Changed library name or description")
        return head

    def views(self):
        result = {}
        for alias, path in self.paths.items():
            rid, obj = self.ids[alias], self.commits[alias]
            require(self.tree[PurePosixPath(path)]["id"] == obj["root_id"], f"{alias} 来源树和视图根不一致")
            result[alias] = {"repo": rid, "path": path, "name": obj["repo_name"], "desc": obj["repo_desc"],
                             "base": target(self.rows, "VirtualRepo", rid)[4], "root": obj["root_id"],
                             "head": obj["commit_id"], "parent": obj["parent_id"], "ctime": obj["ctime"],
                             "size_head": target(self.rows, "RepoSize", rid)[3]}
        return result

    def export(self, api, root, db, other):
        require(sql.stopped(api, root, db) == (self.rows, other, self.keys), "停服后业务行、模式或自增计数不符")
        files = create.files(api, root)
        for key, expected in self.added.items():
            kind, repo, prefix, tail = key.split("/")
            require(fx.object_data(root, repo, kind, prefix + tail) == expected, "提交父链、描述或目录字节不符")
            files.pop(key)
        require(files == self.files, "已有对象、块或新增对象集合不符")
        obj = self.commits["origin"]
        return {"storage": share.data.storage(api, root), "rows_sha256": api.digest(self.rows),
                "other_sha256": other, "counters_sha256": api.digest(self.keys), "views": self.views(),
                "head": obj["commit_id"], "root": obj["root_id"], "parent": obj["parent_id"],
                "size_head": target(self.rows, "RepoSize", self.origin)[3],
                "removed": {a: self.ids[a] for a in PATHS if a not in self.paths}}
