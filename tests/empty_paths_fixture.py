"""在同一停服副本对照普通 v1 空文件及目录写入、自动事件和 C 续写。"""

from copy import deepcopy
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
create = SimpleNamespace(**runpy.run_path(str(HERE / "repo_create_fixture.py")))
first, cc, share, v1, require = create.first, create.cc, create.share, create.v1, create.require
PHASES = ("first", "restart", "takeover", "verify")
EMPTY, DIR, PARENTS = "seafile_post_empty_file", "seafile_post_dir", "seafile_mkdir_with_parents"
POP = ["pop_event", "seaf_server.event"]
WRITER = "writer@example.test"
MISSING = "00000000-0000-4000-8000-000000000000"
EXISTS = (503, "file already exists")
FAILED = (500, "Failed to put dir")


@dataclass(frozen=True)
class Step:
    name: str
    method: str
    parent: str
    leaf: str
    # 独立指定预期路径。None 表示不应新建提交，包括成功的幂等请求。
    path: str | None = None
    error: tuple | None = None
    user: str | None = v1.OWNER
    repo: str | None = None

    @property
    def publishes(self):
        return self.path is not None

    @property
    def scheduled(self):
        return self.publishes and self.method in (first.POST, EMPTY)

    def request(self, repo):
        args = [self.method, self.repo if self.repo is not None else repo]
        if self.method == first.POST:
            args.append(v1.INPUT)
        return args + [self.parent, self.leaf, self.user]

    def expected(self):
        if self.error:
            return {"ret": -1, "err_code": self.error[0], "err_msg": self.error[1]}
        return {"ret": 0}


def plan(phase):
    if phase == "takeover":
        yield Step("c-empty", EMPTY, "/团队/收件/待办", "接管.txt", "/团队/收件/待办/接管.txt")
        yield Step("c-parents", PARENTS, "/团队", "收件/接管目录", "/团队/收件/接管目录")
        yield Step("c-file", first.POST, "/docs", v1.FILES[2][0], "/docs/a-C.txt")
    if phase != "first":
        return
    for prefix, method in (("empty", EMPTY), ("dir", DIR), ("parents", PARENTS)):
        yield Step(prefix + "-null", method, "/", "new", user=None, repo="bad",
                   error=(503, "Argument should not be null"))
        yield Step(prefix + "-bad-id", method, "/", "new", repo="bad", error=(503, "Invalid repo id"))
        yield Step(prefix + "-missing-repo", method, "/", "new", repo=MISSING, error=(503, "Invalid repo"))
        yield Step(prefix + "-missing-parent", method, "/absent", "new", error=FAILED)
        yield Step(prefix + "-long", method, "/", "长" * 85 + "x",
                   error=(503, "Invalid file name" if method == EMPTY else "Invalid dir name"))
    yield Step("empty-slash", EMPTY, "/", "a/b", error=(503, "Invalid file name"))
    yield Step("dir-slash", DIR, "/", "a/b", error=(503, "Invalid dir name"))
    yield Step("parents-absolute", PARENTS, "/", "/abs", error=(503, "Invalid relative path"))
    yield Step("parents-dotdot", PARENTS, "/", "a/../b", error=(503, "Invalid dir name"))
    yield Step("parents-file-child", PARENTS, "/docs", "z-已有.txt/child", error=FAILED)
    yield Step("parents-file", PARENTS, "/docs", "z-已有.txt")
    yield Step("parents-empty", PARENTS, "/docs", "")
    yield Step("parents-interior-slash", PARENTS, "/", "two//parts", error=FAILED)
    yield Step("file", first.POST, "/docs", v1.FILES[1][0], "/docs/首次 写入.txt")
    yield Step("dir-nfc", DIR, "docs///", "Cafe\u0301", "/docs/Café", user=WRITER)
    yield Step("dir-existing", DIR, "/docs", "Café", error=EXISTS)
    yield Step("empty-on-dir", EMPTY, "/docs", "Café", error=EXISTS)
    yield Step("empty-interior-slash", EMPTY, "/docs//Café", "absent", error=FAILED)
    yield Step("empty-nfc", EMPTY, "docs/Cafe\u0301///", "e\u0301.txt", "/docs/Café/é.txt", user=WRITER)
    yield Step("empty-existing", EMPTY, "/docs/Café", "é.txt", error=EXISTS)
    yield Step("dir-on-file", DIR, "/docs/Café", "é.txt", error=EXISTS)
    yield Step("parents", PARENTS, "\\", "团队/收件///", "/团队/收件", user=WRITER)
    yield Step("parents-existing", PARENTS, "/", "团队/收件")
    yield Step("parents-prefix", PARENTS, "/", "团队/收件/待办", "/团队/收件/待办")
    yield Step("parents-decomposed", PARENTS, "/", "de\u0301", "/de\u0301")
    yield Step("empty-deep", EMPTY, "/团队/收件/待办", "草稿.txt", "/团队/收件/待办/草稿.txt", user=WRITER)
    yield Step("empty-name", EMPTY, "/docs", "", "/docs/")
    yield Step("dir-dot", DIR, "/docs/", ".", "/docs/.")


def ordered(entries):
    return sorted(entries.values(), key=lambda e: e["name"], reverse=True)


def listing(path):
    return "/" + "/".join(path)


class History(v1.History):
    """由普通库快照推导每次变更，不借用服务端给出的对象 ID、提交描述或父链。"""

    def __init__(self, seed):
        super().__init__(seed.repo)
        self.objects, self.commits = deepcopy(seed.objects), deepcopy(seed.commits)
        self.entries = deepcopy(seed.entries)
        self.tree = {(): {"docs": deepcopy(seed.docs)}, ("docs",): {e["name"]: e for e in self.entries}}

    def intermediate(self, name, window, added):
        # 两层 mkdir 还会写入只创建第一层时的根。其 mtime 在最终根中已被覆盖。
        # 仅用写入时间窗内的秒值重算，停服时由 verify 再逐字校验并拒绝多余对象。
        choices = []
        for stamp in range(window[0], window[1] + 1):
            entry = {"id": v1.ZERO, "mode": 0o40000, "mtime": stamp, "name": name}
            entries = ordered({**self.tree[()], name: entry})
            data = v1.fs_bytes({"dirents": entries, "type": 3, "version": 1})
            oid = v1.sha1(data)
            if f"fs/{self.repo}/{oid[:2]}/{oid[2:]}" in added:
                choices.append(data)
        require(len(choices) == 1, "缺少或重复写入递归建目录的中间根")
        self.store("fs", choices[0])

    def plan_tree(self, step):
        parts = tuple(step.path[1:].split("/"))
        timed = [parts[:i] for i in range(1, len(parts) + 1)]
        directories = timed if step.method in (DIR, PARENTS) else timed[:-1]
        return set(self.tree).union(directories), timed

    def append_path(self, step, window, ctime, stamps, added):
        parts = tuple(step.path[1:].split("/"))
        # 新项先创建，然后逐层返回更新祖先的 mtime，最后才建提交。
        times = [*reversed(stamps), ctime]
        require(len(stamps) == len(parts) and all(type(t) is int for t in [*window, *times])
                and 0 < window[0] <= times[0] and times == sorted(times) and ctime <= window[1],
                f"{step.name} 提交或目录项时间不在写入窗口内")
        if step.method == PARENTS and len(parts) == 2 and parts[:1] not in self.tree:
            self.intermediate(parts[0], [window[0], times[0]], added)
        oid = v1.ZERO
        directory = step.method in (DIR, PARENTS)
        if directory:
            self.tree[parts] = {}
        if step.method == first.POST:
            data = dict(v1.FILES)[step.leaf]
            self.store("blocks", data)
            oid = self.store("fs", v1.fs_bytes(v1.file_object(data)))
        for i in reversed(range(len(parts))):
            name = parts[i]
            children = self.tree.setdefault(parts[:i], {})
            entry = {"id": oid, "mode": 0o40000, "mtime": stamps[i], "name": name}
            if i == len(parts) - 1 and not directory:
                entry.update(mode=0o100644, modifier=step.user, size=len(data) if step.method == first.POST else 0)
                self.entries.append(entry)
            children[name] = entry
            oid = self.directory(ordered(children))
        title = step.leaf.rstrip("/") if step.method == PARENTS else parts[-1]
        desc = f'Added directory "{title}"' if directory else f'Added "{title}"'
        self.append_commit(step, oid, desc, ctime)

    def append_commit(self, step, oid, desc, ctime):
        commit = self.commits[-1].copy()
        commit.update(commit_id="", root_id=oid, creator_name=step.user,
                      description=desc, ctime=ctime, parent_id=self.head)
        commit["commit_id"] = v1.commit_id(json.dumps(commit).encode())
        self.store("commits", json.dumps(commit, ensure_ascii=False).encode())
        self.commits.append(commit)


def publication(previous, h, scheduled):
    """文件写入异步推进两张统计表，目录写入仅推进分支和 RepoInfo。"""
    expected = first.published(previous, h)
    first.target(expected, "RepoInfo", h.repo)[6] = h.commits[-1]["creator_name"]
    old = {**expected, "RepoSize": previous["RepoSize"], "RepoFileCount": previous["RepoFileCount"]}
    return old, expected if scheduled else old


def event(api, cases, name, call, history, window):
    msg = json.dumps({"msg_type": "repo-update", "repo_id": history.repo, "commit_id": history.head})
    response = json.loads(call["text"])["ret"]
    require(isinstance(response, dict) and set(response) == {"content", "ctime"}, f"{name} 自动事件结构不符")
    stamp = response["ctime"]
    require(type(stamp) is int and window[0] <= history.commits[-1]["ctime"] <= stamp <= window[1]
            and window[1] <= call["window"][0], f"{name} 自动事件发布时间不符")
    first.record(api, cases, name + "-event", call, {"content": msg, "ctime": stamp}, ("content", "ctime"))
    return stamp


class Session(first.Session):
    def __init__(self, api, server, db, history, rows):
        super().__init__(api, server, db, [], history, rows)
        self.updates = []
        for name in ("first_file_probe.py", "repo_create_probe.py"):
            api.docker("cp", HERE / name, f"{server.container_id}:/tmp/{name}")
        identity = {key: server.evidence[key] for key in ("pid", "binary", "sha256", "config")}
        identity["client_sha256"] = create.CLIENT_SHA256
        server.run(HERE / "empty_paths_probe.py", {"identity": identity})

    def write(self, step):
        h = self.history
        request = step.request(h.repo)
        content = dict(v1.FILES)[step.leaf].hex() if step.method == first.POST else None
        response = self.server.run(HERE / "empty_paths_probe.py", {
            "pid": self.server.evidence["pid"], "requests": [request], "input": content,
            "queries": first.sqlite_queries() if self.db is None else {},
        })
        rows = first.mysql_rows(self.db) if self.db is not None else response["rows"]
        call, = response["calls"]
        require(call["request"] == self.api.digest(request), f"{step.name} 实际写请求不符")
        self.frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                            self.api.digest(call["typed"])])
        call["request"] = request
        first.record(self.api, self.cases, step.name, call, step.expected())
        before = set(h.objects)
        if not step.publishes:
            if step.scheduled:
                # 幂等删除也可能把统计推进到最近一次改名的提交。
                self.settle(step, rows)
            else:
                require(rows == self.rows, f"{step.name} 不应改变业务表")
            if step.name == "parents-interior-slash":
                # C 先建 two，再因内部的空路径分量失败。留下一个未被分支引用的 FS 对象。
                h.intermediate("two", call["window"], response["added"])
            self.drained(step.name)
        else:
            self.read_tree(step.name, rows, step, call["window"], response["added"])
            self.settle(step, rows)
            self.read_totals(step.name)
        require(sorted(h.objects.keys() - before) == response["added"], f"{step.name} 新增对象集合不符")

    def drained(self, label):
        (call,), rows = self.probe([POP], inspect=True)
        first.record(self.api, self.cases, label + "-drained", call, {"ret": None})
        require(rows == self.rows, f"{label} 队列读回时数据库不符")

    def read_tree(self, label, rows, step=None, window=None, added=None):
        h = self.history
        head = first.target(rows, "Branch", h.repo)[3]
        paths, timed = h.plan_tree(step) if step else (set(h.tree), [])
        paths = sorted(paths)
        requests = [[first.COMMIT, h.repo, 1, head]]
        requests.extend([first.LIST, h.repo, head, listing(p)] for p in paths)
        # 让写入后的第一条 RPC 立即取出自动事件，报告的顺序与真实调用一致。
        calls, _ = self.probe([POP, POP, *requests] if step else requests)
        if step:
            update, drained, *calls = calls
        listings = dict(zip(paths, calls[1:], strict=True))
        if step:
            stamps = []
            for path in timed:
                entries = json.loads(listings[path[:-1]]["text"])["ret"] or []
                matches = [e["mtime"] for e in entries if e["obj-name"] == path[-1]]
                require(len(matches) == 1, f"{label} 目录项缺失或重名")
                stamps.append(matches[0])
            h.append_path(step, window, first.target(rows, "RepoInfo", h.repo)[3], stamps, added)
            stamp = event(self.api, self.cases, label, update, h, window)
            first.record(self.api, self.cases, label + "-drained", drained, {"ret": None})
            c = h.commits[-1]
            self.updates.append({"name": label, "method": step.method, "head": h.head, "parent": c["parent_id"],
                                 "root": c["root_id"], "ctime": c["ctime"], "event_ctime": stamp})
        c = h.commits[-1]
        require(head == h.head, f"{label} 分支与预期提交 ID 不符")
        first.record(self.api, self.cases, label + "-commit", calls[0], {
            "id": h.head, "repo-id": h.repo, "version": 1, "root-id": c["root_id"], "ctime": c["ctime"],
            "creator": v1.ZERO, "creator-name": c["creator_name"], "desc": c["description"],
            "parent-id": c["parent_id"], "second-parent-id": None,
        }, ("id", "root-id", "ctime", "parent-id"))
        for path, call in listings.items():
            name = label + "-list" + listing(path)
            entries = ordered(h.tree[path])
            if entries:
                first.record(self.api, self.cases, name, call, list(map(first.dirent, entries)), ("obj-id", "mtime"))
            else:
                # 空目录的线格式为 null，原版客户端将其解码成 []。
                call["request"][2] = "<head>"
                first.record(self.api, self.cases, name, call, {"ret": None})

    def settle(self, step, rows):
        h = self.history
        scheduled = step.scheduled
        pending, expected = publication(self.rows, h, scheduled)
        immediate = scheduled and rows == expected
        deadline = time.monotonic() + 30
        while rows != expected:
            require(scheduled and rows == pending, f"{step.name} 分支、摘要或统计发生非预期变更")
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{step.name} 统计未追上 master")
            time.sleep(0.1)
            _, rows = self.probe(inspect=True)
        self.rows = rows
        self.stats[step.name] = {
            "head": first.target(rows, "RepoSize", h.repo)[3], "count": len(h.entries), "size": h.size,
            "scheduled": scheduled, "immediate": immediate, "converged": scheduled,
        }

    def read_totals(self, label):
        super().read_totals(label)
        (call,), rows = self.probe([["get_repo_status", self.history.repo]], inspect=True)
        first.record(self.api, self.cases, label + "-status", call, {"ret": 1})
        require(rows == self.rows, f"{label} 统计、摘要或其它表在回读时改变")

    def read(self, label):
        h = self.history
        self.drained(label)
        self.read_tree(label, self.rows)
        self.read_totals(label)
        reads = []
        for parent, entries in sorted(h.tree.items()):
            for entry in ordered(entries):
                if "size" not in entry:
                    continue
                name, oid = entry["name"], entry["id"]
                # 空名的列表项可见，但不能通过尾斜线与父路径区分。
                if name:
                    reads.append(([first.LOOKUP, h.repo, listing((*parent, name))], oid))
                blocks = ""
                if oid != v1.ZERO:
                    # 改名保留文件对象和块，按对象 ID 查预期内容。
                    obj = json.loads(h.objects[f"fs/{h.repo}/{oid[:2]}/{oid[2:]}"])
                    blocks = "".join(block + "\n" for block in obj["block_ids"])
                reads += [
                    (["seafile_get_file_size", h.repo, 1, oid], entry["size"]),
                    (["seafile_list_file_blocks", h.repo, oid, 0, -1], blocks),
                ]
        calls, _ = self.probe([request for request, _ in reads])
        for i, (call, (_, expected)) in enumerate(zip(calls, reads, strict=True)):
            first.record(self.api, self.cases, f"{label}-file-{i}", call, {"ret": expected})


def run_copy(api, backend, seed, factory, programs, *, history=History, session_type=Session, steps=plan):
    with TemporaryDirectory(prefix="empty-paths-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        result = {"processes": [], "cases": [], "phases": {}}
        if db is not None:
            db.restore(seed.snapshot)
            require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == seed.info["mysql_image"],
                    "MySQL 镜像与造数实例不同")
            result["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(result["mysql_uuid"] != seed.info["mysql_uuid"], "复用了造数实例")
        h, rows = history(seed.history), deepcopy(seed.rows)
        require(first.stopped(api, current, db) == (rows, seed.info["other_sha256"])
                and api.storage_manifest(current) == seed.info["storage"], "未还原同一初始快照")
        # 原版服务尚未启动。在每份隔离副本上设置同一只读状态，并核实仅改变这一列。
        cc.seed_rows(current, db, {"seed": [{"sql": "UPDATE RepoInfo SET status=1 WHERE repo_id=?",
                                             "params": [h.repo]}]})
        first.target(rows, "RepoInfo", h.repo)[7] = 1
        require(first.stopped(api, current, db) == (rows, seed.info["other_sha256"]), "库状态造数不符")
        result["input_sha256"] = api.digest([share.database(api, current, db), seed.info["storage"]])
        for phase in PHASES:
            original = factory is None or phase in ("takeover", "verify")
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db) as server:
                result["processes"].append(share.identify(api, server, backend, db, original, programs))
                require(api.docker("inspect", "--format", "{{.Image}}", server.container_id) == programs["image"],
                        "实际服务镜像不符")
                session = session_type(api, server, db, h, rows)
                session.read(phase + "-before")
                for step in steps(phase):
                    session.write(step)
                server.stop_and_export(after)
            # 每次先停服，再查全部历史、原文及业务表，用刚导出的副本启动下一阶段。
            h.verify(after, seed.template)
            rows, other = first.stopped(api, after, db)
            require(rows == session.rows and other == seed.info["other_sha256"], f"{phase} 停服数据库不符")
            result["cases"].extend({**case, "phase": phase} for case in session.cases)
            result["phases"][phase] = {
                "stats": session.stats, "updates": session.updates, "storage": api.storage_manifest(after),
                "frames_sha256": api.digest(session.frames), "rows_sha256": api.digest(rows),
                "head": h.head, "parent": h.commits[-1]["parent_id"], "root": h.commits[-1]["root_id"],
            }
            current = after
        return result


def run(replay, backend, candidate=None, *, sql_dir=None):
    return run_scenario(replay, backend, candidate, sql_dir, run_copy)


def run_scenario(replay, backend, candidate, sql_dir, copy):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "原版或数据库后端不符")
    programs = {}
    with TemporaryDirectory(prefix="empty-paths-") as tmp:
        seed = first.prepare(replay, backend, Path(tmp), programs, sql_dir)
        copies = [copy(replay, backend, seed, None, programs) for _ in range(2)]
        identity = {"backend": backend, "container": seed.info["process"]["container"]}
        digest = cc.compare(replay, copies, identity)
        if candidate is not None:
            copies.append(copy(replay, backend, seed, candidate, programs))
            cc.compare(replay, copies, identity)
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": create.CLIENT_SHA256,
                "programs": programs, "source": seed.info, "sha256": digest,
                "calls": len(copies[0]["cases"]), "cases": copies[0]["cases"],
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
