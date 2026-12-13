"""同端 C 造数、两次独立自比，然后从相同快照验证跨库候选、重启及原版续写。"""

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
merge = SimpleNamespace(**runpy.run_path(str(HERE / "virtual_merge_fixture.py")))
obj, create, fx, first, v1, sql = merge.obj, merge.create, merge.fx, merge.first, merge.v1, merge.sql
share, cc, require, target = merge.share, merge.cc, merge.require, merge.target
PHASES, step, POP = merge.PHASES, merge.step, merge.POP
PROBE = HERE / "cross_transfer_probe.py"
CONFIG = "[web_copy]\nmax_files=3\nmax_size=1\n"
REQUESTS = "51feb1c86562d874271626b45f2108ebc2c6807b52afcfb438484852683c2a7d"
EXPECTED = "9358f62c51935df0f86dc21c877baeda4ad0d26573cde853c4e77bbc8f9bf521"
PROFILE = "same-owner-ordinary-libraries"
GET, CANCEL = "get_copy_task", "cancel_copy_task"
MOVE, COPY = "seafile_move_file", "seafile_copy_file"
GUARD = b"second unshared copy object\n"
LARGE = b"x" * (1 << 20)
USAGE = 2 * 69 + len(GUARD) + len(LARGE)
QUOTA = USAGE + len(LARGE)
EMPTY = v1.fs_bytes({"block_ids": [], "size": 0, "type": 1, "version": 1})
INTERNAL = "Internal error when copy or move"


def setup():
    profile = cc.frozen("v6/cross-library-move.json", REQUESTS)["profiles"][PROFILE]
    frozen = cc.frozen("v6/cross-library-move.expected.json", EXPECTED)[PROFILE]["c_setup"]
    symbols = profile["symbols"]
    require(symbols["owner"] == v1.OWNER and len(frozen) == 6, "冻结的跨库造数不完整")
    symbols.update(sample=v1.INPUT, file_oid=fx.FILE)
    items = []
    for item, ans in zip(profile["c_setup"], frozen, strict=True):
        require(item["name"] == ans["name"], "原版造数和预期错位")
        items.append(dict(name=item["name"], request=item["request"], frozen=True,
                          raw=ans["raw"], python=ans["python"]))
    items.extend([
        step("C-empty", [sql.POST, "$source", "/transfer", "empty.txt", "$owner"]),
        step("C-guard", [first.POST, "$source", v1.INPUT, "/", "guard.bin", "$owner"]),
        step("C-size-boundary", [first.POST, "$source", v1.INPUT, "/", "large.bin", "$owner"]),
        step("C-set-quota", ["set_user_quota", "$owner", QUOTA]),
        step("C-quota", ["get_user_quota", "$owner"], QUOTA),
        step("C-usage", ["seafile_get_user_quota_usage", "$owner"], USAGE),
    ])
    return symbols, items


def prepare(api, backend, tmp, programs, sql_dir):
    base, root = tmp / "v2", tmp / "source"
    base.mkdir()
    root.mkdir()
    if backend == "mysql" and sql_dir is None:
        sql_dir = fx.mysql_scripts(api, tmp)
    snapshot, info = share.data.prepare(api, backend, base, "granted", sql_dir)
    symbols, items = setup()
    info.update(cases=[], v2_manifest=share.data.MANIFEST, v6=[REQUESTS, EXPECTED], payload_sha256=fx.PAYLOAD,
                guard_sha256=hashlib.sha256(GUARD).hexdigest(), large_sha256=hashlib.sha256(LARGE).hexdigest())
    with cc.sandbox(api, snapshot) as db:
        if db is not None:
            db.restore(snapshot)
            info["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == info["mysql_image"],
                    "造数 MySQL 镜像不符")
        with api.CServer(base, db, config_append=CONFIG) as server:
            info["process"] = fx.identify(api, server, db, programs, True)
            for item in items:
                request = cc.substitute(item["request"], symbols)
                content = None
                if request[0] == first.POST:
                    content = {"guard.bin": GUARD, "large.bin": LARGE}.get(request[4], fx.SAMPLE.read_bytes())
                call, = server.run(HERE / "first_file_probe.py", {
                    "pid": server.evidence["pid"], "requests": [request], "queries": {},
                    "input": content.hex() if content else None,
                })["calls"]
                require(call["request"] == api.digest(request), "造数请求不符")
                info["cases"].append(create.record(api, "c_setup", item, symbols, {**call, "inspect": {}}))
                if request[0] not in (first.POST, sql.POST):
                    continue
                rid = request[1]
                deadline = time.monotonic() + 30
                while True:
                    rows = fx.poll(server, db)
                    head = target(rows, "Branch", rid)[3]
                    if any(r[1] == rid and r[3] == head for r in rows["RepoSize"]):
                        break
                    require(time.monotonic() < deadline, f"{item['name']} 造数统计未收敛")
                    time.sleep(.1)
            server.stop_and_export(root)
        rows, other, counters = sql.stopped(api, root, db)
        snapshot = db.snapshot() if db else None
        info.update(storage=share.data.storage(api, root), rows_sha256=api.digest(rows), other_sha256=other,
                    counters_sha256=api.digest(counters), database_sha256=share.database(api, root, db))
        seed = SimpleNamespace(root=root, snapshot=snapshot, info=info, symbols=symbols, rows=rows,
                               other=other, counters=counters, files=create.files(api, root))
        seed.state = State(seed)
        info["views"] = deepcopy(seed.state.views)
        return seed


@dataclass(frozen=True)
class Transfer:
    name: str
    sources: tuple
    names: tuple
    move: bool = False
    mode: str = "sync"
    replace: int = 0
    path: str = "/"
    renamed: tuple = ()
    reason: str = ""
    progress: tuple = (0, 0)
    reverse: bool = False
    leave_unread: bool = False

    @property
    def src(self):
        return "target" if self.reverse else "source"

    @property
    def dst(self):
        return "source" if self.reverse else "target"

    @property
    def changed(self):
        if self.reason:
            return ()
        return (self.dst, self.src) if self.move else (self.dst,)

    @property
    def task(self):
        return "$task-" + self.name if self.mode == "tracked" else None

    def item(self):
        request = [MOVE if self.move else COPY, "$" + self.src, "/", first.compact(self.sources),
                   "$" + self.dst, self.path, first.compact(self.names)]
        if self.move:
            request.append(self.replace)
        request.extend([obj.WRITER, int(self.mode != "untracked"), int(self.mode == "sync")])
        if self.mode == "sync" and self.reason:
            return create.failure(self.name, request, self.reason, 500)
        item = step(self.name, request, {"background": self.mode != "sync", "task-id": self.task})
        item["python"] = {"ret": {"background": self.mode != "sync", "task_id": self.task}}
        return item

    def status(self, running=False, counters=None):
        done, total = counters if counters is not None else self.progress
        canceled = self.reason == "canceled"
        reason = self.reason if self.reason and not canceled and not running else None
        result = {"done": done, "total": total, "canceled": canceled and not running,
                  "failed": bool(reason), "failed-reason": reason, "successful": not self.reason and not running}
        item = step(self.name + ("-active" if running else "-terminal"), [GET, self.task], result)
        item["python"] = {"ret": {k.replace("-", "_"): v for k, v in result.items()}}
        return item


REPORT, GUARD_NAME, TREE = ("report.txt",), ("guard.bin",), ("transfer",)
WRITES = {
    "steps": (
        Transfer("cancel-move", REPORT + GUARD_NAME, ("discard.txt", "guard.bin"), move=True, mode="tracked",
                 reason="canceled", progress=(1, 2)),
        Transfer("sync-missing", ("missing",), REPORT, move=True, reason="Failed to move"),
        Transfer("sync-missing-dir", REPORT, REPORT, path="/missing", reason="Failed to copy"),
        Transfer("failed-publish", REPORT, REPORT, path="/missing", mode="tracked", reason=INTERNAL,
                 progress=(1, 1)),
        Transfer("missing-member", REPORT + ("absent",), REPORT + ("absent",), move=True, mode="tracked",
                 reason=INTERNAL),
        Transfer("empty-name", ("",), REPORT, mode="tracked", reason="Invalid arguments"),
        Transfer("too-many", TREE + GUARD_NAME + REPORT, ("a", "b", "c"), mode="tracked", reason="Too many files"),
        Transfer("oversize", ("large.bin", "report.txt"), ("big", "small"), move=True, mode="tracked",
                 reason="Folder or file size is too large"),
        Transfer("quota-equality", ("large.bin",), ("large.bin",), mode="tracked", reason="Quota is full"),
        Transfer("copy-directory-and-file", TREE + GUARD_NAME, ("tree", "copy.bin"), mode="tracked", progress=(3, 3)),
        Transfer("copy-collision", REPORT, REPORT, path="/out", renamed=("report (1).txt",)),
        Transfer("copy-untracked", REPORT, ("loose.txt",), mode="untracked"),
        Transfer("copy-for-restart", REPORT, ("pending.txt",), mode="tracked", leave_unread=True),
        Transfer("move-overwrite", GUARD_NAME, REPORT, move=True, path="/out", replace=1),
        Transfer("move-ignore-replace", REPORT, REPORT, move=True, mode="tracked", path="/out", replace=1,
                 renamed=("report (2).txt",), progress=(1, 1)),
        Transfer("move-untracked", TREE, ("incoming",), move=True, mode="untracked"),
    ),
    "after_restart": (),
    "after_c_handoff": (
        Transfer("C-return-two", ("copy.bin", "loose.txt"), ("returned.bin", "returned.txt"),
                 move=True, reverse=True),
    ),
    "verify": (),
}


class State(obj.State):
    """两个库各用自己的存储。由旧树和请求重建新树，不沿用受测端给出的复制结果。"""

    def __init__(self, seed):
        self.symbols, self.rows = seed.symbols.copy(), deepcopy(seed.rows)
        self.counters, self.other, self.files = seed.counters.copy(), seed.other, seed.files.copy()
        self.objects, self.views, self.templates, self.unchecked = {}, {}, {}, set()
        for alias in ("source", "target"):
            rid = self.symbols[alias]
            for name in self.files:
                kind, repo, prefix, tail = name.split("/")
                if repo == rid:
                    self.objects[name] = fx.object_data(seed.root, repo, kind, prefix + tail)
            head = target(self.rows, "Branch", rid)[3]
            commit = self.templates[alias] = fx.commit(seed.root, rid, head)
            self.origin = rid
            size, count = self.totals(commit["root_id"])
            require((size, count) == ((USAGE, 5) if alias == "source" else (0, 1)) and
                    target(self.rows, "RepoSize", rid)[2:] == [size, head] and
                    target(self.rows, "RepoFileCount", rid)[2] == count and
                    target(self.rows, "RepoOwner", rid)[2] == v1.OWNER, "造数统计或归属不符")
            self.views[alias] = dict(repo=rid, head=head, root=commit["root_id"], ctime=commit["ctime"],
                                     size=size, file_count=count)
        self.origin = self.symbols["source"]
        for name, data in (("report.txt", fx.SAMPLE.read_bytes()), ("guard.bin", GUARD), ("large.bin", LARGE)):
            oid = self.child(self.views["source"]["root"], name)
            self.expect("blocks", data)
            require(oid == self.expect("fs", v1.fs_bytes(v1.file_object(data))), "造数内容不符")
        require(self.child(self.views["source"]["root"], "transfer/nested/folder.txt") == fx.FILE and
                self.child(self.views["source"]["root"], "transfer/empty.txt") == v1.ZERO, "造数目录不符")

    def copy_entry(self, entry, name, destination):
        oid = entry["id"]
        if "size" in entry:
            data = EMPTY if oid == v1.ZERO else self.objects[obj.key("fs", self.origin, oid)]
            for block in json.loads(data)["block_ids"]:
                source = obj.key("blocks", self.origin, block)
                self.expect("blocks", self.objects[source], destination)
            new_id = self.expect("fs", data, destination)
            return {**entry, "id": new_id, "modifier": obj.WRITER, "name": name}
        children = [self.copy_entry(e, e["name"], destination) for e in self.entries(oid).values()]
        new_id = self.expect("fs", v1.fs_bytes(dict(dirents=children, type=3, version=1)),
                             destination) if children else v1.ZERO
        return {**entry, "id": new_id, "name": name}

    def publish_transfer(self, alias, head, root, desc, window):
        v = self.views[alias]
        rid = v["repo"]
        actual = self.commit(rid, head)
        stamp = sql.in_window(actual["ctime"], window)
        expected = dict(self.templates[alias], root_id=root, description=desc, creator_name=obj.WRITER,
                        commit_id=head, ctime=stamp, parent_id=v["head"])
        require(actual == expected and self.expect("commits", json.dumps(expected).encode(), rid) == head,
                f"{alias} 的根、父链、作者或说明不符，实际说明 {actual['description']!r}，预期 {desc!r}")
        size, count = self.totals(root)
        v.update(head=head, root=root, ctime=stamp, size=size, file_count=count)
        target(self.rows, "Branch", rid)[3] = head
        target(self.rows, "RepoInfo", rid)[3] = stamp
        target(self.rows, "RepoInfo", rid)[6] = obj.WRITER
        target(self.rows, "RepoSize", rid)[2:] = [size, head]
        target(self.rows, "RepoFileCount", rid)[2] = count
        return dict(alias=alias, **v, parent=actual["parent_id"], creator=obj.WRITER, description=desc)

    def apply(self, change, rows, window):
        source, dest = self.views[change.src], self.views[change.dst]
        self.origin = source["repo"]
        before = self.entries(source["root"])
        if change.reason:
            # 第一项的块与文件对象已完成。取消或目标目录缺失均不发布目录，也不删除来源。
            if change.reason in ("canceled", "Failed to copy"):
                self.copy_entry(before[change.sources[0]], change.names[0], dest["repo"])
            return []
        entries = [self.copy_entry(before[old], name, dest["repo"])
                   for old, name in zip(change.sources, change.renamed or change.names, strict=True)]
        self.origin = dest["repo"]
        head = target(rows, "Branch", self.origin)[3]
        root = self.entries(dest["root"])
        parent = root if change.path == "/" else self.entries(root["out"]["id"])
        for entry in entries:
            require((entry["name"] in parent) == (change.replace == 1 and change.mode == "sync"), "重名处理不符")
            parent[entry["name"]] = entry
        if change.path != "/":
            commit = self.commit(self.origin, head)
            timestamp = self.entries(commit["root_id"])["out"]["mtime"]
            sql.in_window(timestamp, [window[0], commit["ctime"]])
            root["out"] = dict(root["out"], id=self.directory(parent), mtime=timestamp)
        n = len(entries)
        suffix = f" and {n-1} more files" if n > 1 else ""
        noun = " directory" if n == 1 and "size" not in entries[0] else ""
        desc = f'Added{noun} "{change.names[0]}"{suffix}'
        commits = [self.publish_transfer(change.dst, head, self.directory(root), desc, window)]
        if change.move:
            self.origin = source["repo"]
            for name in change.sources:
                del before[name]
            action = "Removed directory" if noun else "Deleted"
            desc = f'{action} "{max(change.sources)}"{suffix}'
            head = target(rows, "Branch", self.origin)[3]
            commits.append(self.publish_transfer(change.src, head, self.directory(before), desc,
                                                 [commits[0]["ctime"], window[1]]))
        return commits


def immediate(before, rows, state, commits, sync):
    """可异步发布目标、来源；任一库的两张统计表只能同时处于发布前或发布后。"""
    # cross_repo_move 在来源删除成功后才调度目标统计。上一步已收敛，此处没有旧任务可发布新头。
    if len(commits) == 2:
        destination, source = commits
        if target(rows, "RepoSize", destination["repo"])[3] == destination["head"]:
            rid = source["repo"]
            require(target(rows, "Branch", rid)[3] == source["head"]
                    and target(rows, "RepoInfo", rid) == target(state.rows, "RepoInfo", rid),
                    "目标统计早于来源删除完成")
    pending = deepcopy(state.rows)
    for commit in commits:
        rid = commit["repo"]
        for table in ("RepoSize", "RepoFileCount"):
            target(pending, table, rid)[:] = target(before, table, rid)
    for commit in commits:
        rid = commit["repo"]
        if target(rows, "RepoSize", rid)[3] == commit["head"]:
            for table in ("RepoSize", "RepoFileCount"):
                target(pending, table, rid)[:] = target(state.rows, table, rid)
    if not sync:
        # 后台任务返回时可以还未执行，只接受目标先于来源的发布顺序。
        for commit in reversed(commits):
            if pending == rows:
                return
            rid = commit["repo"]
            if target(pending, "RepoSize", rid)[3] == commit["head"]:
                break
            target(pending, "RepoInfo", rid)[:] = target(before, "RepoInfo", rid)
            if pending == rows:
                return
            target(pending, "Branch", rid)[:] = target(before, "Branch", rid)
    require(pending == rows, "首次采样不符合目标先发布、来源后删除或统计事务的顺序")


class Session(merge.Session):
    def guard(self, tx):
        return obj.key("fs", self.state.symbols["source"], obj.file_id(GUARD))

    def delta(self):
        return self.server.run(HERE / "virtual_merge_probe.py", self.state.files)

    def links(self, tx, added):
        symbols = self.state.symbols
        return [[name.replace(symbols[tx.dst], symbols[tx.src]), name]
                for name in sorted(added) if name.startswith("blocks/")]

    def cancel(self, tx, item):
        symbols = self.state.symbols
        result = self.server.run(PROBE, {
            "pid": self.server.evidence["pid"], "request": cc.substitute(item["request"], symbols),
            "guard": self.guard(tx),
        }, timeout=35)
        require(result["lease_break"] is True, "未收到第二个源文件的打开信号")
        first_call, *calls = result["calls"]
        items = [item, tx.status(running=True), step(tx.name + "-cancel", [CANCEL, tx.task]),
                 step(tx.name + "-repeat", [CANCEL, tx.task], -1)]
        for current, call in zip(items, [first_call, *calls], strict=True):
            if current is item:
                self.capture(tx, call)
            require(call["request"] == self.api.digest(cc.substitute(current["request"], symbols)), "取消实际请求不符")
            self.frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                                self.api.digest(call["typed"])])
            self.record(current, call)
        return first_call, result["lease_break"]

    def capture(self, tx, call):
        token = json.loads(call["text"])["ret"]["task-id"]
        create.check_id(token)
        require(token not in self.state.symbols.values(), "后台任务 ID 重用")
        self.state.symbols[tx.task[1:]] = token

    def events(self, change, commits, end):
        items = [step(f"{change.name}-event-{c['alias']}", POP, "$event") for c in commits]
        items.append(step(change.name + "-drained", POP, None))
        events = []
        for item, call, commit in zip(items, self.call(items), [*commits, None], strict=True):
            if commit:
                msg = dict(msg_type="repo-update", repo_id=commit["repo"], commit_id=commit["head"])
                stamp = sql.in_window(json.loads(call["text"])["ret"]["ctime"], [commit["ctime"], end])
                self.state.symbols["event"] = dict(content=json.dumps(msg), ctime=stamp)
                events.append(dict(**msg, ctime=stamp))
            self.record(item, call)
        return events

    def wait_failure(self, tx, deadline):
        """错误也要等到最后一次写入机会结束。每个过渡帧单列，不重复发送传输请求。"""
        polls = []
        item = tx.status()
        previous = (0, 0)
        while True:
            require(time.monotonic() < deadline, f"{tx.name} 未等到失败终态")
            call, = self.call([item])
            result = json.loads(call["text"])["ret"]
            require(isinstance(result, dict), f"{tx.name} 未读到后台任务")
            if result["failed"]:
                self.record(item, call)
                return result, call["window"], polls
            done, total = result["done"], result["total"]
            require(type(done) is int and type(total) is int and previous[0] <= done <= total <= tx.progress[1]
                    and previous[1] <= total and done <= tx.progress[0], f"{tx.name} 过渡进度回退或越界")
            previous = done, total
            active = tx.status(running=True, counters=previous)
            frame = create.record(self.api, self.phase, active, self.state.symbols, {**call, "inspect": {}})
            polls.append(dict(window=call["window"], done=done, total=total,
                              raw=frame["raw"], decoded=frame["decoded"]))
            time.sleep(.05)

    def transfer(self, tx):
        state, item = self.state, tx.item()
        lease_break = False
        if tx.reason == "canceled":
            call, lease_break = self.cancel(tx, item)
        else:
            call, = self.call([item])
            if tx.task:
                self.capture(tx, call)
            self.record(item, call)
        before = deepcopy(state.rows)
        initial = rows = fx.poll(self.server, self.db)
        deadline = time.monotonic() + 30
        task, terminal_window, polls = None, None, []
        if tx.task and tx.reason and tx.reason != "canceled":
            task, terminal_window, polls = self.wait_failure(tx, deadline)
            rows = fx.poll(self.server, self.db)
        while any(target(rows, "Branch", state.symbols[a])[3] == state.views[a]["head"] or
                  target(rows, "RepoSize", state.symbols[a])[3] != target(rows, "Branch", state.symbols[a])[3]
                  for a in tx.changed):
            require(time.monotonic() < deadline, f"{tx.name} 分支或统计未收敛")
            time.sleep(.1)
            rows = fx.poll(self.server, self.db)
        delta = self.delta()
        state.receive(delta["added"])
        window = call["window"] if tx.mode == "sync" else [call["window"][0], delta["time"]]
        commits = state.apply(tx, rows, window)
        require(not state.unchecked, f"{tx.name} 额外对象 {sorted(state.unchecked)}")
        immediate(before, initial, state, commits, tx.mode == "sync")
        require(rows == state.rows, f"{tx.name} 统计、分支、摘要或其它表不符")
        links = self.links(tx, delta["added"])
        if links:
            require(self.server.run(PROBE, {"links": links}) == [True] * len(links), "跨库同卷块不是硬链接")
        events = self.events(tx, commits, delta["time"])
        if tx.task:
            checks = []
            if not tx.reason:
                checks.append(step(tx.name + "-already-finished", [CANCEL, tx.task], -1))
            if not tx.leave_unread:
                if task is None:
                    checks.append(tx.status())
                checks += [step(tx.name + "-retired", [GET, tx.task], None),
                           step(tx.name + "-cancel-retired", [CANCEL, tx.task])]
            for check, response in zip(checks, self.call(checks), strict=True):
                self.record(check, response)
                if check["name"] == tx.name + "-terminal":
                    task = json.loads(response["text"])["ret"]
                    terminal_window = response["window"]
        require(fx.poll(self.server, self.db) == state.rows, "取回任务或事件后业务表发生变化")
        self.writes.append(dict(name=tx.name, window=window, end=delta["time"], commits=commits,
                                views=deepcopy(state.views), events=events, task=task,
                                terminal_window=terminal_window, polls=polls, lease_break=lease_break,
                                unread=tx.leave_unread, returned=call["window"][1],
                                hard_links=links, added=sorted(delta["added"]),
                                immediate_sha256=self.api.digest(initial), rows_sha256=self.api.digest(rows)))


def readback(session, label, handoff):
    items = [step(label + "-no-event", POP, None)]
    for alias in ("source", "target"):
        items.append(step(f"{label}-{alias}-size", ["seafile_server_repo_size", "$" + alias],
                          session.state.views[alias]["size"]))
    for alias, path, oid in (
        ("source", "/transfer/nested/folder.txt", None), ("source", "/report.txt", None),
        ("source", "/guard.bin", None), ("source", "/large.bin", obj.file_id(LARGE)),
        ("target", "/out/report.txt", obj.file_id(GUARD)), ("target", "/out/report (1).txt", fx.FILE),
        ("target", "/out/report (2).txt", fx.FILE), ("target", "/incoming/nested/folder.txt", fx.FILE),
        ("target", "/tree/nested/folder.txt", fx.FILE), ("target", "/tree/empty.txt", v1.sha1(EMPTY)),
        ("target", "/pending.txt", fx.FILE),
        ("target", "/discard.txt", None), ("target", "/copy.bin", None if handoff else obj.file_id(GUARD)),
        ("target", "/loose.txt", None if handoff else fx.FILE),
        ("source", "/returned.bin", obj.file_id(GUARD) if handoff else None),
        ("source", "/returned.txt", fx.FILE if handoff else None),
    ):
        items.append(step(f"{label}-{alias}{path}", [first.LOOKUP, "$" + alias, path], oid))
    items.append(step(label + "-blocks", ["seafile_list_file_blocks", "$target", fx.FILE, 0, -1],
                      v1.sha1(fx.SAMPLE.read_bytes()) + "\n"))
    session.read(items)


def exercise(session):
    phase = session.phase
    if phase == "steps":
        session.read([step("unknown-get", [GET, "not-a-task"], None), step("unknown-cancel", [CANCEL, "not-a-task"]),
                      step("initial-no-event", POP, None)])
    elif phase == "after_restart":
        session.read([step("restart-forgotten", [GET, "$task-copy-for-restart"], None),
                      step("restart-cancel-forgotten", [CANCEL, "$task-copy-for-restart"])])
    elif phase == "after_c_handoff":
        readback(session, "C-reopens", False)
    for change in WRITES[phase]:
        session.transfer(change)
    readback(session, phase, phase in PHASES[2:])


def run_copy(api, seed, programs, factory):
    with TemporaryDirectory(prefix="cross-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            report["mysql_uuid"] = merge.restore(api, seed, db)
        state = deepcopy(seed.state)
        require(sql.stopped(api, current, db) == (state.rows, state.other, state.counters)
                and create.files(api, current) == state.files, "未还原同端数据库或对象快照")
        report["input_sha256"] = api.digest([share.database(api, current, db), seed.info["storage"]])
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db, config_append=CONFIG) as server:
                report["processes"].append(fx.identify(api, server, db, programs, original))
                session = Session(api, server, db, state, phase, report["cases"])
                exercise(session)
                report["phases"][phase] = session.export(after)
            current = after
        report["actual_calls"] = len(report["cases"]) + sum(
            len(w["polls"]) for phase in report["phases"].values() for w in phase["writes"])
        return report


LENGTHS = (98, 22, 44, 20)


def compare(api, backend, seed, copies):
    source = seed.info
    order = [p for p, count in zip(PHASES, LENGTHS, strict=True) for _ in range(count)]
    require(len(source["cases"]) == 12, "跨库造数请求不完整")
    for copy in copies:
        require([c["phase"] for c in copy["cases"]] == order, "四阶段协议调用不完整")
        require(tuple(copy["phases"]) == PHASES and len(copy["processes"]) == len(PHASES)
                and copy["input_sha256"] == api.digest([source["database_sha256"], source["storage"]]),
                "起始快照、进程或阶段不符")
        before = source["views"]
        phases = copy["phases"]
        for phase, row in phases.items():
            require(row["before"] == before, "重启或接管未沿用停服状态")
            for tx, write in zip(WRITES[phase], row["writes"], strict=True):
                expected = tx.status()["raw"]["ret"] if tx.task and not tx.leave_unread else None
                require(write["name"] == tx.name and write["task"] == expected and write["unread"] == tx.leave_unread
                        and write["lease_break"] == (tx.reason == "canceled")
                        and tuple(c["alias"] for c in write["commits"]) == tx.changed,
                        f"{tx.name} 进度、取消时序或提交顺序不符")
            before = row["views"]
        for first_phase, second_phase in (PHASES[:2], PHASES[2:]):
            require(all(phases[first_phase][k] == phases[second_phase][k] for k in
                        ("storage", "views", "rows_sha256", "other_sha256", "counters_sha256")),
                    "重启后对象、业务行或主键漂移")
    return cc.compare(api, copies, {"backend": backend, "container": source["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    require(replay.file_sha256(fx.SAMPLE) == fx.PAYLOAD, "v6 文件摘要不符")
    programs = {}
    with TemporaryDirectory(prefix="cross-transfer-") as tmp:
        seed = prepare(replay, backend, Path(tmp), programs, sql_dir)
        copies = [run_copy(replay, seed, programs, None) for _ in range(2)]
        digest = compare(replay, backend, seed, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, programs, candidate))
            compare(replay, backend, seed, copies)
        cases = copies[0]["cases"]
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": seed.info, "calls": len(cases), "cases": cases, "sha256": digest,
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
