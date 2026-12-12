"""普通 v1 库多文件导入及覆盖，两份同端 C 自比后再验候选、重启和原版接管。"""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
from unicodedata import normalize

HERE = Path(__file__).resolve().parent
paths = SimpleNamespace(**runpy.run_path(str(HERE / "empty_paths_fixture.py")))
first, v1, require = paths.first, paths.v1, paths.require
MULTI, PUT = "seafile_post_multi_files", "seafile_put_file"
EXISTING, ORIGINAL = v1.FILES[0]
MISSING = (503, "file does not exist")
INVALID = (503, "Invalid files")
SOURCE = "/tmp/file-import/"


def file_id(data):
    return v1.sha1(v1.fs_bytes(v1.file_object(data))) if data else v1.ZERO


@dataclass(frozen=True)
class Step:
    name: str
    method: str
    names: tuple
    inputs: tuple
    parent: str = "/docs"
    user: str | None = paths.WRITER
    repo: str | None = None
    replace: int = 0
    head: str | None = None
    names_json: str | None = None
    paths_json: str | None = None
    # 实际发布的名字按回执顺序给出，独立核对自动重命名和数组截断。
    output: tuple = ()
    error: tuple | None = None
    residual: int = 0

    @property
    def scheduled(self):
        return bool(self.output)

    def request(self, h):
        repo = self.repo if self.repo is not None else h.repo
        if self.method == MULTI:
            names = self.names_json if self.names_json is not None else json.dumps(self.names)
            inputs = self.paths_json if self.paths_json is not None else json.dumps(
                [SOURCE + str(i) for i in range(len(self.inputs))])
            return [MULTI, repo, self.parent, names, inputs, self.user, self.replace]
        head = {"seed": h.seed, "current": h.head}.get(self.head, self.head)
        return [PUT, repo, SOURCE + "0", self.parent, self.names[0], self.user, head]

    def expected(self):
        if self.error:
            return {"ret": None, "err_code": self.error[0], "err_msg": self.error[1]}
        if self.method == PUT:
            return {"ret": file_id(self.inputs[0])}
        rows = [{"name": name, "id": file_id(data), "size": len(data)}
                for name, data in zip(self.output, self.inputs)]
        return {"ret": json.dumps(rows, ensure_ascii=False)}

    def description(self):
        first_name = normalize("NFC", self.names[0])
        if self.method == PUT:
            return f'Modified "{first_name}"'
        suffix = f" and {len(self.names) - 1} more files" if len(self.names) > 1 else ""
        return f'Added "{first_name}"{suffix}.'


def put(label, data, name=EXISTING, **kw):
    return Step(label, PUT, (name,), (data,), **kw)


def plan(phase):
    if phase == "takeover":
        yield Step("c-batch", MULTI, ("接管.txt",), (v1.FILES[2][1],), output=("接管.txt",), user=v1.OWNER)
        yield put("c-put", b"C replaced\n", "接管.txt", output=("接管.txt",), user=v1.OWNER, head="current")
    if phase != "first":
        return
    for label, method in (("multi", MULTI), ("put", PUT)):
        for suffix, message, kwargs in (
            ("null", "Argument should not be null", dict(repo="bad", user=None)),
            ("bad-id", "Invalid repo id", dict(repo="bad")),
            ("missing-repo", "Invalid repo", dict(repo=paths.MISSING)),
            ("slashes", "Invalid parent dir", dict(parent="/docs//sub")),
        ):
            yield Step(label + "-" + suffix, method, (EXISTING,), (b"ignored",), error=(503, message), **kwargs)
    for suffix, kwargs in (
        ("invalid-json", dict(names_json="[")), ("empty", dict(paths_json="[]")),
        ("object", dict(names_json="{}")), ("non-string", dict(paths_json='["/tmp/file-import/0", 7]')),
    ):
        yield Step("multi-" + suffix, MULTI, ("a",), (b"ignored",), error=INVALID, **kwargs)
    yield Step("multi-invalid-name", MULTI, ("a", "a/b"), (b"ignored", None), error=(517, "a/b"))
    yield Step("multi-missing-dir", MULTI, ("a",), (b"orphan",), parent="/absent",
               error=(504, "Failed to put file"), residual=1)
    yield put("put-missing-input", None, repo=paths.MISSING, error=(503, "Invalid input file"))
    yield put("put-bad-name", b"ignored", "a/b", error=(503, "Invalid filename"))
    yield put("put-missing-dir", b"ignored", parent="/absent", error=MISSING)
    yield put("put-missing", b"ignored", "absent", error=MISSING)
    yield put("put-bad-head", b"ignored", head=v1.ZERO, error=(503, "Invalid commit"))

    # 当前分支只新增根文件。在旧基点上改 docs 下的文件，应发布一个无冲突双亲提交。
    yield Step("multi-root", MULTI, ("root",), (b"root",), parent="/", output=("root",))
    yield put("put-old-missing", b"ignored", "root", parent="/", head="seed", error=MISSING)
    yield put("put-old-merge", b"from old head", head="seed", output=(EXISTING,))
    yield put("put-old-same", ORIGINAL, head="seed")
    yield put("put-current-same", b"from old head", user=v1.OWNER, head="current")
    yield put("put-empty", b"", output=(EXISTING,))
    yield put("put-retry", None, error=(503, "Invalid input file"))
    yield put("put-current", ORIGINAL, head="current", output=(EXISTING,))

    names = ("first", "second")
    yield Step("multi-partial", MULTI, names, (b"retry", None), error=(500, "Failed to index blocks"), residual=1)
    yield Step("multi-retry", MULTI, names, (b"retry", b""), output=names)
    yield Step("multi-duplicates", MULTI, (EXISTING, EXISTING, "first"), (ORIGINAL, ORIGINAL, b"retry"),
               output=("z-已有 (1).txt", "z-已有 (2).txt", "first (1)"))
    yield Step("multi-replace", MULTI, ("first", "first"), (b"superseded", b"winner"), replace=1,
               output=("first", "first"))
    yield Step("multi-extra-source", MULTI, ("short",), (b"short", b"extra source"), output=("short",))
    yield Step("multi-extra-name", MULTI, ("long", "unused"), (b"long",), output=("long",))
    yield paths.Step("dir-nfc", paths.DIR, "/", "Cafe\u0301", "/Café")
    yield Step("multi-nfc", MULTI, ("n\u0301.txt",), (b"decomposed",), parent="Cafe\u0301///",
               names_json='["\\u006e\u0301.txt"]', output=("ń.txt",))
    yield put("put-nfc", v1.FILES[1][1], "n\u0301.txt", parent="Cafe\u0301///", output=("ń.txt",))


class History(paths.History):
    def __init__(self, seed):
        super().__init__(seed)
        self.seed = seed.head

    def index(self, step):
        # 后一个输入缺失时，先前成功索引的文件和块仍在。过长的路径数组也会全部索引。
        for data in step.inputs[:step.residual] if step.error else step.inputs:
            if data:
                self.store("blocks", data)
                self.store("fs", v1.fs_bytes(v1.file_object(data)))

    def commit(self, step, root, stamp, parent, second=None):
        c = self.commits[0].copy()
        c.update(root_id=root, creator_name=step.user, ctime=stamp, parent_id=parent,
                 description="Auto merge by system" if second else step.description())
        if second:
            c.update(second_parent_id=second, new_merge=1)
        c["commit_id"] = v1.commit_id(json.dumps(c).encode())
        return c

    def save(self, c):
        self.store("commits", json.dumps(c, ensure_ascii=False).encode())
        self.commits.append(c)

    def publish(self, step, window, ctime, listings, added):
        def stamp(path, name):
            matches = [e["mtime"] for e in listings[path] if e["obj-name"] == name]
            require(len(matches) == 1, f"{step.name} 目录项缺失或重名")
            return matches[0]

        parent = tuple(normalize("NFC", step.parent).strip("/").split("/")) if step.parent != "/" else ()
        directory = self.tree[parent]
        times = []
        for i, name in enumerate(step.output):
            if name in step.output[i + 1:]:
                continue  # 同批覆盖仅最后一份可见，前面的文件已索引。
            data = step.inputs[i]
            times.append(stamp(parent, name))
            directory[name] = {"id": file_id(data), "mode": 0o100644, "modifier": step.user,
                               "mtime": times[-1], "name": name, "size": len(data)}
        if parent:
            times.append(stamp((), parent[0]))
            self.tree[()][parent[0]].update(id=self.directory(paths.ordered(directory)), mtime=times[-1])
        require(all(type(t) is int for t in [*window, *times, ctime])
                and 0 < window[0] <= times[0] and times == sorted(times) and times[-1] <= ctime <= window[1],
                f"{step.name} 文件、目录或提交时间不在调用窗口内")
        self.entries = [e for entries in self.tree.values() for e in entries.values() if "size" in e]
        root = self.directory(paths.ordered(self.tree[()]))
        previous, second = self.head, None
        if step.head == "seed":
            # 第二父以初始快照为基点，根中没有当前分支新增的 root 文件。
            remote = self.directory([self.tree[()]["docs"]])
            candidates = [self.commit(step, remote, t, self.seed) for t in range(times[-1], ctime + 1)]
            matches = [c for c in candidates if
                       f"commits/{self.repo}/{c['commit_id'][:2]}/{c['commit_id'][2:]}" in added]
            require(len(matches) == 1, "缺少唯一的旧 head 侧提交")
            self.save(matches[0])
            second = self.head
        self.save(self.commit(step, root, ctime, previous, second))


def record(api, cases, step, request, call):
    require(call["request"] == api.digest(request), f"{step.name} 实际写请求不符")
    if step.head == "current":
        request = [*request[:-1], "<head>"]
    typed = call["typed"]
    expected = step.expected()
    if step.method == MULTI:
        require(typed is None, "批量方法没有原版客户端解码")
    else:
        decoded = {"error": expected["err_msg"]} if step.error else expected
        require(api.canonical(typed) == api.canonical(decoded), f"{step.name} 原版客户端解码不符")
    sources = {str(i): hashlib.sha256(data).hexdigest() for i, data in enumerate(step.inputs) if data is not None}
    require(call["sources"] == sources, f"{step.name} 来源文件内容不符")
    first.record(api, cases, step.name, {**call, "request": request}, expected)
    cases[-1]["sources_sha256"] = api.digest(sources)
    cases[-1]["added"] = {kind: sum(k.startswith(kind + "/") for k in call["added"])
                          for kind in ("commits", "fs", "blocks")}
    if step.method == MULTI:
        cases[-1]["decoded"] = None


class Session(paths.Session):
    def __init__(self, api, server, db, history, rows):
        super().__init__(api, server, db, history, rows)
        api.docker("cp", HERE / "empty_paths_probe.py", f"{server.container_id}:/tmp/empty_paths_probe.py")

    def write(self, step):
        if step.method == paths.DIR:
            return super().write(step)
        h = self.history
        request = step.request(h)
        call = self.server.run(HERE / "file_import_probe.py", {
            "pid": self.server.evidence["pid"], "request": request,
            "inputs": [data.hex() if data is not None else None for data in step.inputs],
            "queries": first.sqlite_queries() if self.db is None else {},
        })
        rows = first.mysql_rows(self.db) if self.db is not None else call["rows"]
        record(self.api, self.cases, step, request, call)
        self.frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                            self.api.digest(call["typed"]) if step.method == PUT else None])
        before = set(h.objects)
        h.index(step)
        if step.output:
            self.publish(step, rows, call["window"], call["added"])
            self.settle(step, rows)
            self.read_totals(step.name)
        else:
            require(rows == self.rows, f"{step.name} 失败或相同内容不应改变数据库")
            self.drained(step.name)
        require(sorted(h.objects.keys() - before) == call["added"], f"{step.name} 新增或残留对象不符")

    def publish(self, step, rows, window, added):
        h, label = self.history, step.name
        head = first.target(rows, "Branch", h.repo)[3]
        directories = sorted(h.tree)
        requests = [paths.POP, paths.POP, [first.COMMIT, h.repo, 1, head]]
        requests.extend([first.LIST, h.repo, head, paths.listing(p)] for p in directories)
        (update, drained, commit, *calls), _ = self.probe(requests)
        listings = {p: json.loads(c["text"])["ret"] for p, c in zip(directories, calls, strict=True)}
        h.publish(step, window, first.target(rows, "RepoInfo", h.repo)[3], listings, added)
        require(head == h.head, f"{label} 分支与预期提交 ID 不符")
        stamp = paths.event(self.api, self.cases, label, update, h, window)
        first.record(self.api, self.cases, label + "-drained", drained, {"ret": None})
        c = h.commits[-1]
        first.record(self.api, self.cases, label + "-commit", commit, {
            "id": head, "repo-id": h.repo, "version": 1, "root-id": c["root_id"], "ctime": c["ctime"],
            "creator": v1.ZERO, "creator-name": c["creator_name"], "desc": c["description"],
            "parent-id": c["parent_id"], "second-parent-id": c["second_parent_id"],
        }, ("id", "root-id", "ctime", "parent-id", "second-parent-id"))
        for p, call in zip(directories, calls, strict=True):
            entries = list(map(first.dirent, paths.ordered(h.tree[p])))
            first.record(self.api, self.cases, label + "-list" + paths.listing(p), call, entries, ("obj-id", "mtime"))
        evidence = {"name": label, "method": step.method, "head": head, "parent": c["parent_id"],
                    "root": c["root_id"], "ctime": c["ctime"], "event_ctime": stamp}
        if c["second_parent_id"]:
            evidence.update(second_parent=c["second_parent_id"], base=h.commits[-2]["parent_id"], conflict=False)
        self.updates.append(evidence)


def run_copy(api, backend, seed, factory, programs):
    return paths.run_copy(api, backend, seed, factory, programs, history=History, session_type=Session, steps=plan)


def run(replay, backend, candidate=None, *, sql_dir=None):
    return paths.run_scenario(replay, backend, candidate, sql_dir, run_copy)
