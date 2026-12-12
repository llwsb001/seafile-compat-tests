"""从普通库首文件继续写入、改名和删除。独立推导提交、目录、块和事件。"""

from dataclasses import dataclass
from functools import partial
import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
paths = SimpleNamespace(**runpy.run_path(str(HERE / "empty_paths_fixture.py")))
first, v1, require = paths.first, paths.v1, paths.require
DELETE, BATCH, RENAME = "seafile_del_file", "seafile_batch_del_files", "seafile_rename_file"
V6_SHA256 = "4f53cdac0d62e9def3d78c3b08ebd491f9c9d2cf2355f52554c3c95060ff676d"
MISSING_FILE = (503, "file does not exist")
INVALID = (503, "Invalid filename")
BAD_LIST = (500, "Failed to del file")


def frozen():
    data = (HERE.parent / "fixtures/v6/file-writes.json").read_bytes()
    require(hashlib.sha256(data).hexdigest() == V6_SHA256, "v6 file-writes 冻结请求已改变")
    profile = json.loads(data)["profiles"]["ordinary-library-files"]
    symbols = {"$owner": v1.OWNER, "$writer": paths.WRITER}
    return {row["name"]: [symbols.get(x, x) for x in row["request"]]
            for phase in ("steps", "after_restart", "after_c_handoff") for row in profile[phase]}


@dataclass(frozen=True)
class Change:
    name: str
    method: str
    args: tuple
    # 描述、实际移除路径及改名目标独立于输入。批量请求中的重复和缺失项也可能计入描述。
    description: str | None = None
    removed: tuple = ()
    renamed: str | None = None
    error: tuple | None = None
    user: str | None = v1.OWNER
    repo: str | None = None
    result: int = 0

    @property
    def publishes(self):
        return self.description is not None

    @property
    def scheduled(self):
        return self.method in (DELETE, BATCH) and self.error is None and self.result == 0

    def request(self, repo):
        return [self.method, self.repo if self.repo is not None else repo, *self.args, self.user]

    def expected(self):
        if self.error:
            return {"ret": -1, "err_code": self.error[0], "err_msg": self.error[1]}
        return {"ret": self.result}

    def times(self):
        # 单目录删除从内到外更新全部祖先。批量删除只更新每个命中项的直接父目录。
        parents = [parts(path)[:-1] for path in self.removed]
        if self.method == DELETE:
            parent = parents[0]
            return [parent[:n] for n in reversed(range(1, len(parent) + 1))]
        if self.method == BATCH:
            return [p for i, p in enumerate(parents) if p and p not in parents[i + 1:]]
        return []


def plan(phase):
    source = frozen()

    def original(name, **expected):
        method, repo, *args, user = source[name]
        require(repo == "$repo", "v6 目标库参数不符")
        if method in (paths.DIR, paths.PARENTS, paths.EMPTY):
            return paths.Step(name, method, *args, user=user, **expected)
        return Change(name, method, tuple(args), user=user, **expected)

    if phase == "takeover":
        yield original("c-appends-next-empty-file", path="/outgoing/handoff.txt")
        yield Change("c-rename", RENAME, ("/docs", "Café.txt", "终稿.txt"), 'Renamed "Café.txt"',
                     ("/docs/Café.txt",), "终稿.txt")
        yield paths.Step("c-file", first.POST, "/docs", v1.FILES[2][0], "/docs/a-C.txt")
    if phase != "first":
        return
    for prefix, method, args in (("delete", DELETE, ("/docs", '["z-已有.txt"]')),
                                 ("batch", BATCH, ('["/docs"]',)),
                                 ("rename", RENAME, ("/docs", "z-已有.txt", "new"))):
        yield Change(prefix + "-null", method, args, user=None, repo="bad",
                     error=(503, "Argument should not be null"))
        yield Change(prefix + "-bad-id", method, args, repo="bad", error=(503, "Invalid repo id"))
        yield Change(prefix + "-missing-repo", method, args, repo=paths.MISSING, error=(503, "Invalid repo"))
    yield Change("rename-same-missing", RENAME, ("/absent", "x", "x"), repo=paths.MISSING)
    yield Change("rename-missing-parent", RENAME, ("/absent", "a", "b"), error=MISSING_FILE)
    yield Change("rename-missing-source", RENAME, ("/docs", "a", "z-已有.txt"), error=MISSING_FILE)
    for label, name in (("slash", "a/b"), ("dotdot", ".."), ("long", "长" * 85 + "x")):
        yield Change("rename-" + label, RENAME, ("/docs", "z-已有.txt", name), error=INVALID)
    yield Change("delete-missing-parent", DELETE, ("/absent", '["x"]'), result=-1)
    for label, value in (("malformed", "["), ("empty", "[]"), ("object", "{}"),
                         ("non-string", '["z-已有.txt", 1]')):
        yield Change("delete-" + label, DELETE, ("/docs", value), error=BAD_LIST)
        yield Change("batch-" + label, BATCH, (value,))
    yield Change("batch-empty-path", BATCH, ('[""]',))

    yield Change("batch-empty-root", BATCH, ('["/docs"]',), 'Removed directory "docs"', ("/docs",))
    yield original("post-dir", path="/outgoing")
    yield paths.Step("restore-docs", paths.DIR, "/", "docs", "/docs")
    yield paths.Step("restore-file", first.POST, "/docs", v1.FILES[0][0], "/docs/z-已有.txt")
    yield original("mkdir-parents", path="/team/incoming")
    yield original("mkdir-existing-is-idempotent")
    yield original("post-empty-file", path="/team/incoming/草稿.txt")
    yield original("post-existing-rejected", error=paths.EXISTS)
    yield original("post-dir-invalid-name-rejected", error=(503, "Invalid dir name"))
    yield original("post-file-missing-parent", error=paths.FAILED)
    yield original("mkdir-rejects-absolute-relative-path", error=(503, "Invalid relative path"))
    yield Change("rename-interior-slash", RENAME, ("/team//incoming", "草稿.txt", "other"),
                 error=(503, "faile to rename file 草稿.txt"))
    yield Change("delete-interior-slash", DELETE, ("/team//incoming", '["草稿.txt"]'), error=BAD_LIST)
    yield original("rename-file", description='Renamed "草稿.txt"',
                   removed=("/team/incoming/草稿.txt",), renamed="送审.txt")
    yield original("rename-conflict", error=paths.EXISTS)
    yield original("post-second-empty-file", path="/team/incoming/second.txt")
    yield paths.Step("keep", paths.EMPTY, "/team/incoming", "keep.txt", "/team/incoming/keep.txt")
    yield paths.Step("file", first.POST, "/docs", v1.FILES[1][0], "/docs/首次 写入.txt")
    yield paths.Step("archive", paths.DIR, "/docs", "archive", "/docs/archive")
    yield paths.Step("inside", paths.EMPTY, "/docs/archive", "inside", "/docs/archive/inside")
    yield Change("rename-directory", RENAME, ("docs///", "archive", "资料"),
                 'Renamed directory "archive"', ("/docs/archive",), "资料")
    yield Change("rename-real", RENAME, ("/docs", "z-已有.txt", "Cafe\u0301.txt"),
                 'Renamed "z-已有.txt"', ("/docs/z-已有.txt",), "Café.txt", user=paths.WRITER)
    yield Change("rename-same-nfc", RENAME, ("/docs", "Cafe\u0301.txt", "Café.txt"))
    yield Change("delete-after-rename", DELETE, ("/docs", '["z-已有.txt"]'))
    yield Change("delete-many", DELETE, ("team/incoming///", '["second.txt","absent","送审.txt","送审.txt"]'),
                 'Deleted "送审.txt" and 1 more files', ("/team/incoming/送审.txt", "/team/incoming/second.txt"))
    yield paths.Step("survivor", paths.EMPTY, "/team/incoming", "留", "/team/incoming/留")
    yield Change("delete-directory", DELETE, ("/docs", '["资料"]'), 'Removed directory "资料"', ("/docs/资料",))
    yield Change("batch-absent", BATCH, ('["/absent"]',), 'Deleted "absent"')
    yield Change("batch-cross", BATCH,
                 ('["", "/docs/首次 写入.txt", "team/incoming/keep.txt///", "/docs/首次 写入.txt", "/lost"]',),
                 'Deleted "首次 写入.txt" and 3 more files', ("/docs/首次 写入.txt", "/team/incoming/keep.txt"),
                 user=paths.WRITER)

    # 阶段 5 才实现两次库内移动。独立准备同名目标，保留 v6 删除、重试及批量请求的原始字符串。
    for name in ("review.txt", "review (1).txt"):
        yield paths.Step("prepare-" + name, paths.EMPTY, "/outgoing", name, "/outgoing/" + name)
    yield original("delete-within-directory", description='Deleted "review.txt"', removed=("/outgoing/review.txt",))
    yield original("delete-missing-file-is-idempotent")
    yield original("batch-delete-from-repo-root-paths", description='Deleted "review (1).txt" and 1 more files',
                   removed=("/outgoing/review (1).txt", "/team"))


def parts(path):
    return tuple(path.removeprefix("/").split("/"))


class History(paths.History):
    def plan_tree(self, step):
        if not isinstance(step, Change):
            return super().plan_tree(step)
        directories = set(self.tree)
        for path in map(parts, step.removed):
            affected = {p for p in directories if p[:len(path)] == path}
            directories -= affected
            if step.renamed:
                directories.update((*path[:-1], step.renamed, *p[len(path):]) for p in affected)
        return directories, step.times()

    def append_path(self, step, window, ctime, stamps, added):
        if not isinstance(step, Change):
            return super().append_path(step, window, ctime, stamps, added)
        timed = step.times()
        times = [window[0], *stamps, ctime, window[1]]
        require(len(timed) == len(stamps) and all(type(t) is int and t > 0 for t in times)
                and times == sorted(times), f"{step.name} 提交或目录项时间不在写入窗口内")
        for path in map(parts, step.removed):
            siblings = self.tree[path[:-1]]
            removed = siblings.pop(path[-1])
            if step.renamed:
                require(step.renamed not in siblings, "改名不应覆盖已有条目")
                siblings[step.renamed] = {**removed, "name": step.renamed}
            for p in list(self.tree):
                if p[:len(path)] == path:
                    entries = self.tree.pop(p)
                    if step.renamed:
                        self.tree[(*path[:-1], step.renamed, *p[len(path):])] = entries
        for path, stamp in zip(timed, stamps, strict=True):
            self.tree[path[:-1]][path[-1]]["mtime"] = stamp

        # 自底向上重算，空目录只有零 ID。旧对象与块始终留在 objects，停服后逐一验原文。
        self.entries = []
        for p in sorted(self.tree, key=len, reverse=True):
            entries = paths.ordered(self.tree[p])
            self.entries.extend(e for e in entries if "size" in e)
            oid = self.directory(entries) if entries else v1.ZERO
            if p:
                self.tree[p[:-1]][p[-1]]["id"] = oid
        self.append_commit(step, oid, step.description, ctime)


class Session(paths.Session):
    def read(self, label):
        super().read(label)
        if label != "restart-before":
            return
        source = frozen()
        h = self.history
        c = h.commits[-1]
        names = ["deleted-file-absent-after-restart", "surviving-directory-after-restart",
                 "capture-restarted-tree-root", "read-commit-list-for-conflict-preflight"]
        calls, _ = self.probe([[source[name][0], h.repo, *source[name][2:]] for name in names])
        first.record(self.api, self.cases, names[0], calls[0], {"ret": None})
        first.record(self.api, self.cases, names[1], calls[1], {"ret": v1.ZERO})
        root = {"ret": c["root_id"]}
        require(calls[2]["text"] == first.compact(root) and calls[2]["typed"] == root, "重启根目录 ID 不符")
        normalized = {"ret": "<root>"}
        first.record(self.api, self.cases, names[2],
                     {**calls[2], "text": first.compact(normalized), "typed": normalized}, normalized)
        first.record(self.api, self.cases, names[3], calls[3], [{
            "id": h.head, "repo-id": h.repo, "version": 1, "root-id": c["root_id"], "ctime": c["ctime"],
            "creator": v1.ZERO, "creator-name": c["creator_name"], "desc": c["description"],
            "parent-id": c["parent_id"], "second-parent-id": None,
        }], ("id", "root-id", "ctime", "parent-id"))


def run(replay, backend, candidate=None, *, sql_dir=None):
    copy = partial(paths.run_copy, history=History, session_type=Session, steps=plan)
    report = paths.run_scenario(replay, backend, candidate, sql_dir, copy)
    return {**report, "v6_sha256": V6_SHA256}
