"""复算同库存储中的树、提交和表。只从实际对象提取调用窗口内的秒值。"""

from copy import deepcopy
from dataclasses import dataclass
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unicodedata

HERE = Path(__file__).resolve().parent
paths = SimpleNamespace(**runpy.run_path(str(HERE / "virtual_paths_fixture.py")))
merge = SimpleNamespace(**runpy.run_path(str(HERE / "virtual_merge_objects.py")))
fx, sql, require, target, v1 = paths.fx, paths.sql, paths.require, paths.target, paths.fx.v1
COPY, MOVE, EMPTY = "seafile_copy_file", paths.MOVE, "seafile_post_empty_file"
OWNER, WRITER = v1.OWNER, merge.WRITER
RENAME = "Changed library name or description"


@dataclass(frozen=True)
class Change:
    name: str
    method: str
    src_dir: str
    src_names: tuple
    dst_dir: str
    dst_names: tuple
    src: str = "origin"
    dst: str = "origin"
    replace: int = 0
    user: str = OWNER
    actual: tuple = ()
    merge_desc: str = ""
    rename: bool = False
    flags: tuple = (1, 0)

    def request(self):
        if self.method == EMPTY:
            return [EMPTY, "$origin", self.dst_dir, self.dst_names[0], self.user]
        args = [self.replace] if self.method == MOVE else []
        return [self.method, "$" + self.src, self.src_dir, json.dumps(self.src_names),
                "$" + self.dst, self.dst_dir, json.dumps(self.dst_names), *args, self.user, *self.flags]

    @property
    def split_move(self):
        return self.method == MOVE and self.src != self.dst

    @property
    def into_view(self):
        return self.split_move and self.src == "origin" and self.dst == "doc"

    @property
    def order(self):
        aliases = [self.dst]
        if self.split_move:
            aliases.append(self.src)
        if self.merge_desc:
            aliases.append("origin")
        if self.rename:
            aliases.append("doc")
        return aliases


def title(verb, names, first):
    if len(names) > 1:
        return f'{verb} "{names[0]}" and {len(names) - 1} more files'
    kind = " directory" if first["mode"] == 0o40000 else ""
    return f'{verb}{kind} "{names[0]}"'


class State(merge.State):
    def __init__(self, seed):
        self.symbols = self.ids = seed.symbols
        self.rows, self.counters, self.other = deepcopy(seed.rows), seed.counters, seed.other
        self.files, self.objects, self.views = seed.files.copy(), {}, {}
        self.origin = self.ids["origin"]
        for key in self.files:
            kind, rid, prefix, tail = key.split("/")
            if rid == self.origin and kind == "fs":
                self.objects[key] = fx.object_data(seed.root, rid, kind, prefix + tail)
        for alias, obj in seed.commits.items():
            rid = self.ids[alias]
            size, count = self.totals(obj["root_id"])
            self.views[alias] = dict(repo=rid, path=paths.model.PATHS.get(alias, "/"),
                                     head=obj["commit_id"], root=obj["root_id"], ctime=obj["ctime"],
                                     name=obj["repo_name"], desc=obj["repo_desc"], size=size, file_count=count,
                                     size_head=obj["commit_id"], base=None if alias == "origin" else seed.info["head"])

    def pending(self, change, rows):
        for alias in set(change.order):
            v = self.views[alias]
            rid = v["repo"]
            head = target(rows, "Branch", rid)[3]
            if head == v["head"]:
                return alias + ".Branch"
            if change.rename and alias == "doc":
                if target(rows, "RepoInfo", rid)[2] != change.dst_names[0]:
                    return "doc.RepoInfo"
            elif target(rows, "RepoSize", rid)[3] != head:
                return alias + ".RepoSize"
        if change.merge_desc or change.rename:
            base = target(rows, "VirtualRepo", self.ids["doc"])[4]
            if change.into_view:
                # 来源删除可能晚于回写。等到基准确实变化，随后从父链推导唯一正确的值。
                if base in (self.views["doc"]["base"], self.views["origin"]["head"]):
                    return "doc.base_commit"
            elif base != target(rows, "Branch", self.origin)[3]:
                return "doc.base_commit"
        return None

    def folder(self, root, path):
        return self.entries(self.child(root, path) if path.strip("/") else root)

    def rewrite(self, root, actual, path, window, entries):
        subtree = self.directory(entries) if entries else v1.ZERO
        if path.strip("/"):
            return self.replace(root, actual, path.strip("/").split("/"), window, subtree=subtree)
        return subtree

    def transfer(self, change, alias, observed, window):
        root = self.views[alias]["root"]
        src = tuple(unicodedata.normalize("NFC", s) for s in change.src_names)
        dst = tuple(unicodedata.normalize("NFC", s) for s in change.dst_names)
        if change.method == EMPTY:
            stamp = sql.in_window(self.folder(observed, change.dst_dir)[dst[0]]["mtime"], window)
            files = [dict(mode=0o100644, size=0, modifier=change.user, mtime=stamp, id=v1.ZERO)]
        else:
            source = self.folder(self.views[change.src]["root"], change.src_dir)
            files = [source[name] for name in src]
        if alias == change.dst:
            entries = self.folder(root, change.dst_dir)
            for entry, name in zip(files, change.actual or dst, strict=True):
                require((name in entries) == bool(change.replace), "目标重名或覆盖条件与预期不符")
                entries[name] = {**entry, "name": name}
                if "size" in entry:
                    entries[name]["modifier"] = change.user
            # 同库移动也会写出插入后的中间根。此处的跨目录场景没有共享的非根祖先。
            root = self.rewrite(root, observed, change.dst_dir, window, entries)
            desc = title("Added", dst, files[0])
        if change.method == MOVE and alias == change.src:
            entries = self.folder(root, change.src_dir)
            for name in src:
                del entries[name]
            root = self.rewrite(root, observed, change.src_dir, window, entries)
            desc = title("Deleted" if change.split_move else "Moved", src, files[0])
        return root, desc

    def publish(self, change, alias, head, window, automatic, *, staged=False, second=None):
        view = self.views[alias]
        rid = view["repo"]
        obj = self.commit(rid, head)
        stamp = sql.in_window(obj["ctime"], window)
        bounds = (window[0], stamp)
        user = change.user
        if second is not None:
            # 两个子提交分别只改动 /plain 和视图所在的 /archive 或 /team。
            # 两棵树均已从同一个父提交复算，合并保留两侧各自的目录项及时间。
            first, other = self.entries(view["root"]), self.entries(second["root"])
            src = change.src_dir.strip("/").split("/")[0]
            dst = self.views["doc"]["path"].strip("/").split("/")[0]
            require(src != dst, "竞争写入的目录必须分离")
            name = dst if automatic else src
            root = self.directory({**first, name: other[name]})
            desc = "Auto merge by system"
        elif automatic and change.rename:
            root, desc, user = view["root"], RENAME, OWNER
            view.update(name=change.dst_names[0], path=change.dst_dir + "/" + change.dst_names[0],
                        desc=paths.model.CHANGED)
        elif automatic:
            doc = self.views["doc"]
            root = self.replace(view["root"], obj["root_id"], doc["path"].strip("/").split("/"),
                                bounds, subtree=doc["root"])
            desc = change.merge_desc
        else:
            root, desc = self.transfer(change, alias, obj["root_id"], bounds)
        expected = paths.create.initial_commit(rid, root, view["name"], view["desc"], stamp)
        expected.update(commit_id=head, parent_id=view["head"], description=desc, creator_name=user)
        if second is not None:
            expected.update(second_parent_id=second["head"], new_merge=1)
        data = json.dumps(expected, ensure_ascii=False).encode()
        require(obj == expected and self.expect("commits", data, rid) == head,
                f"{change.name} 的 {alias} 提交、描述、作者或父链不符，实际 {obj!r}，预期 {expected!r}")
        size, count = self.totals(root)
        result = dict(alias=alias, head=head, parent=expected["parent_id"], root=root, ctime=stamp,
                      creator=user, description=desc, size=size, file_count=count, automatic=automatic)
        if staged:
            return result
        if second is not None:
            result.update(second_parent=second, new_merge=1)
        view.update(head=head, root=root, ctime=stamp, size=size, file_count=count)
        target(self.rows, "Branch", rid)[3] = head
        info = target(self.rows, "RepoInfo", rid)
        info[2], info[3], info[6] = view["name"], stamp, user
        if not (automatic and change.rename):
            target(self.rows, "RepoSize", rid)[2:] = [size, head]
            target(self.rows, "RepoFileCount", rid)[2] = count
            view["size_head"] = head
        return result

    def incoming(self, change, heads, window, end):
        """虚拟库先发布。来源删除和异步回写各发布一次，竞争失败的原提交只作为第二亲本。"""
        view = self.publish(change, "doc", heads["doc"], window, False)
        final = self.commit(self.origin, heads["origin"])
        first_id = final["parent_id"]
        sync_first = self.commit(self.origin, first_id)["description"] == change.merge_desc
        returned = window[1]
        # 先回写时，删除必须在 RPC 返回前完成。先删除时，回写可以在返回之后完成。
        deadline = returned if sync_first else end
        second = None
        if final["second_parent_id"] is not None:
            # 独立从原基点推导未曾发布的另一条分支，不能改变当前 master、统计、事件或映射。
            second = self.publish(change, "origin", final["second_parent_id"], (view["ctime"], deadline),
                                  not sync_first, staged=True)
        first = self.publish(change, "origin", first_id, (view["ctime"], returned), sync_first)
        start = max(first["ctime"], second["ctime"]) if second else first["ctime"]
        last = self.publish(change, "origin", heads["origin"], (start, deadline), not sync_first, second=second)
        return [view, first, last]

    def apply(self, change, rows, window, end):
        heads = {alias: target(rows, "Branch", self.ids[alias])[3] for alias in change.order}
        base = heads["origin"]
        if change.into_view:
            commits = self.incoming(change, heads, window, end)
            base, = [c["head"] for c in commits if c["automatic"]]
            require(target(rows, "VirtualRepo", self.ids["doc"])[4] == base, "基准未指向实际发布的回写提交")
        else:
            commits = []
            start = window[0]
            for index, alias in enumerate(change.order):
                automatic = index >= 1 + int(change.split_move)
                head = heads[alias]
                if change.split_move and not automatic and alias == "origin":
                    head = self.commit(self.origin, head)["parent_id"]
                commit = self.publish(change, alias, head, (start, end if automatic else window[1]), automatic)
                commits.append(commit)
                start = commit["ctime"]
        if change.merge_desc or change.rename:
            doc = self.views["doc"]
            self.set_base("doc", base)
            target(self.rows, "VirtualRepo", doc["repo"])[3] = doc["path"]
        for alias, v in self.views.items():
            if alias != "origin":
                require(self.child(self.views["origin"]["root"], v["path"]) == v["root"],
                        f"{change.name} 来源子树与 {alias} 的根不符")
        require(not self.unchecked, f"{change.name} 存在额外对象 {sorted(self.unchecked)}")
        return commits
