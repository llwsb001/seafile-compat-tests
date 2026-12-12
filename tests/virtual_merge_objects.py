"""按实际 RPC 写入和预期传播顺序，独立重建 C 的文件、树、提交和业务行。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import time
from types import SimpleNamespace
import zlib

HERE = Path(__file__).resolve().parent
create = SimpleNamespace(**runpy.run_path(str(HERE / "virtual_create_fixture.py")))
fx, sql, first, v1 = create.fx, create.sql, create.first, create.v1
require, target = create.require, create.target
PATHS = {"origin": "/", "virtual": "/team", "nested": "/team/nested", "archive": "/archive"}
WRITER = "writer@example.test"
PUT = "seafile_put_file"


def file_id(data):
    return v1.sha1(v1.fs_bytes(v1.file_object(data)))


def key(kind, repo, oid):
    return f"{kind}/{repo}/{oid[:2]}/{oid[2:]}"


def conflict_name(mtime):
    # 锁定镜像使用 UTC，冲突文件名使用虚拟库文件的修改时间。
    stamp = time.strftime("%Y-%m-%d-%H-%M-%S", time.gmtime(mtime))
    return f"payload (SFConflict {WRITER} {stamp}).txt"


def description(leaf, extra=0):
    suffix = f" and {extra} more files" if extra else ""
    return f'Added or modified "{leaf}"{suffix}.\n'


class State:
    def __init__(self, seed, published):
        self.symbols, self.rows = published.symbols, published.rows
        self.counters, self.files = published.counters, published.files
        self.other = seed.other
        self.origin = self.symbols["origin"]
        self.views = {}
        self.objects = {}
        for name in seed.files:
            kind, rid, prefix, tail = name.split("/")
            if rid == self.origin:
                self.objects[name] = fx.object_data(seed.root, rid, kind, prefix + tail)
        for alias, path in PATHS.items():
            rid = self.symbols[alias]
            head = target(self.rows, "Branch", rid)[3]
            if alias == "origin":
                obj = fx.commit(seed.root, rid, head)
                base = None
            else:
                v = published.views[alias]
                obj = create.initial_commit(rid, v["root"], alias, alias + " desc", v["ctime"])
                base = v["base"]
            self.views[alias] = dict(repo=rid, head=head, path=path, root=obj["root_id"], base=base,
                                     ctime=obj["ctime"], size=target(self.rows, "RepoSize", rid)[2],
                                     file_count=target(self.rows, "RepoFileCount", rid)[2])
            require(head == obj["commit_id"] and self.totals(obj["root_id"]) ==
                    (self.views[alias]["size"], self.views[alias]["file_count"]), "造数提交或统计不符")

    def receive(self, added):
        self.unchecked = set(added)
        for name, content in added.items():
            require(name not in self.files, "重复存储路径")
            data = bytes.fromhex(content)
            self.files[name] = hashlib.sha256(data).hexdigest()
            if name.startswith("fs/"):
                stream = zlib.decompressobj()
                data = stream.decompress(data)
                require(stream.eof and not stream.unused_data, "FS 压缩流不完整或含尾部")
            self.objects[name] = data

    def expect(self, kind, data, repo=None):
        oid = v1.commit_id(data) if kind == "commits" else v1.sha1(data)
        path = key(kind, repo or self.origin, oid)
        require(self.objects.get(path) == data, f"{kind} 原文、归属或 ID 不符，{path}")
        self.unchecked.discard(path)
        return oid

    def commit(self, repo, head):
        path = key("commits", repo, head)
        require(path in self.unchecked, f"新增提交缺失、重复或归属不符，{path}")
        return json.loads(self.objects[path])

    def entries(self, oid):
        if oid == v1.ZERO:
            return {}
        path = key("fs", self.origin, oid)
        require(path in self.objects, f"来源库缺少目录，{path}")
        obj = json.loads(self.objects[path])
        return {e["name"]: e for e in obj["dirents"]}

    def directory(self, entries):
        items = [entries[name] for name in sorted(entries, reverse=True)]
        return self.expect("fs", v1.fs_bytes({"dirents": items, "type": 3, "version": 1}))

    def child(self, root, path):
        for name in path.strip("/").split("/"):
            root = self.entries(root)[name]["id"]
        return root

    def totals(self, root):
        size = count = 0
        for entry in self.entries(root).values():
            length, n = (entry["size"], 1) if "size" in entry else self.totals(entry["id"])
            size, count = size + length, count + n
        return size, count

    def replace(self, old, observed, parts, window, *, file=None, subtree=None):
        """只从返回的目录读取本次修改秒值。其它字段、未改条目和各级目录 ID 均自行推导。"""
        name, *tail = parts
        entries = self.entries(old)
        actual = self.entries(observed).get(name)
        require(actual is not None, f"本次变更未发布目录项 {name}")
        stamp = sql.in_window(actual["mtime"], window)
        if tail:
            subtree = self.replace(entries[name]["id"], actual["id"], tail, [window[0], stamp],
                                   file=file, subtree=subtree)
        if tail or file is None:
            entry = {"name": name, "id": subtree, "mode": 0o40000, "mtime": stamp}
        else:
            require((name in entries) == (file.method == PUT), "新增或覆盖目标不符")
            self.expect("blocks", file.data)
            oid = self.expect("fs", v1.fs_bytes(v1.file_object(file.data)))
            entry = {"name": name, "id": oid, "mtime": stamp, "mode": 0o100644,
                     "modifier": file.user, "size": len(file.data)}
        return self.directory({**entries, name: entry})

    def merge(self, alias):
        origin = self.child(self.views["origin"]["root"], PATHS[alias])
        remote = self.views[alias]["root"]
        if alias == "virtual":
            # C 造数仅向来源加入 alpha。当前写从虚拟库加入 beta。
            tree = self.directory({**self.entries(origin), "beta.txt": self.entries(remote)["beta.txt"]})
            return tree, description("alpha.txt"), description("beta.txt")
        require(alias == "archive", "未预期的分叉")
        archive = self.entries(origin)
        local = self.entries(archive["item"]["id"])
        files = self.entries(self.child(remote, "item"))
        conflict = conflict_name(files["payload.txt"]["mtime"])
        self.symbols.update(conflict="/item/" + conflict, source_conflict="/archive/item/" + conflict)
        merged = self.directory({**local, "remote.txt": files["remote.txt"],
                                 conflict: {**files["payload.txt"], "name": conflict}})
        # 三方合并递归进入 item，其目录项沿用来源端的 mtime。
        tree = self.directory({**archive, "item": {**archive["item"], "id": merged}})
        return tree, description("local.txt", 2), description(conflict, 1)

    def set_base(self, alias, head):
        self.views[alias]["base"] = head
        target(self.rows, "VirtualRepo", self.symbols[alias])[4] = head

    def publish(self, alias, head, user, desc, window, *, direct=None, subtree=None, path=None):
        v = self.views[alias]
        repo = v["repo"]
        obj = self.commit(repo, head)
        stamp = sql.in_window(obj["ctime"], window)
        if direct or path:
            parts = (direct.path if direct else path).strip("/").split("/")
            subtree = self.replace(v["root"], obj["root_id"], parts, [window[0], stamp],
                                   file=direct, subtree=subtree)
        name = "v6 virtual source" if alias == "origin" else alias
        info = "compatibility fixture" if alias == "origin" else alias + " desc"
        want = create.initial_commit(repo, subtree, name, info, stamp)
        want.update(commit_id=head, parent_id=v["head"], description=desc, creator_name=user)
        require(obj == want and self.expect("commits", json.dumps(want, ensure_ascii=False).encode(), repo) == head,
                f"{alias} 提交、父链、作者或说明不符，实际说明 {obj['description']!r}，预期 {desc!r}")
        size, count = self.totals(subtree)
        v.update(head=head, root=subtree, ctime=stamp, size=size, file_count=count)
        target(self.rows, "Branch", repo)[3] = head
        target(self.rows, "RepoInfo", repo)[3] = stamp
        target(self.rows, "RepoInfo", repo)[6] = user
        target(self.rows, "RepoSize", repo)[2:] = [size, head]
        target(self.rows, "RepoFileCount", repo)[2] = count
        return dict(alias=alias, head=head, root=subtree, parent=obj["parent_id"], ctime=stamp,
                    creator=user, description=desc, size=size, file_count=count)

    def apply(self, change, rows, window, end):
        def head(alias):
            return target(rows, "Branch", self.symbols[alias])[3]

        alias = change.alias
        direct = head(alias)
        if change.both:
            obj = self.commit(self.symbols[alias], direct)
            direct = obj["parent_id"]
            require(isinstance(direct, str), f"{alias} 合并前的直接写入提交缺失")
        leaf = change.path.split("/")[-1]
        title = "Modified" if change.method == PUT else "Added"
        commits = [self.publish(alias, direct, change.user, f'{title} "{leaf}"', window, direct=change)]
        root = self.views[alias]["root"]
        desc = description(leaf)
        if change.both:
            root, remote_desc, desc = self.merge(alias)
            author = target(self.rows, "RepoInfo", self.origin)[6]
            commits.append(self.publish(alias, head(alias), author, remote_desc,
                                        [commits[-1]["ctime"], end], subtree=root))
        for dest in change.forward:
            if dest == "origin":
                subtree, path = root, PATHS[alias]
            else:
                subtree, path = self.child(self.views["origin"]["root"], PATHS[dest]), None
            commits.append(self.publish(dest, head(dest), change.user, desc, [commits[-1]["ctime"], end],
                                        subtree=subtree, path=path))
            self.set_base(alias if dest == "origin" else dest, head("origin"))
        return commits
