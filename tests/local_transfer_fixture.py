"""同库和来源库与虚拟库之间的复制移动。先做同端 C 自比，再启动可选候选。"""

from copy import deepcopy
import json
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
obj = SimpleNamespace(**runpy.run_path(str(HERE / "local_transfer_objects.py")))
paths, fx, sql, require, target = obj.paths, obj.fx, obj.sql, obj.require, obj.target
cc, share, first, create, PHASES = paths.cc, paths.share, paths.first, paths.create, paths.PHASES
Change, COPY, MOVE, EMPTY, WRITER = obj.Change, obj.COPY, obj.MOVE, obj.EMPTY, obj.WRITER
LENGTHS = (102, 86, 73, 33)
POP = paths.POP
RESULT = {"ret": {"background": False, "task-id": None}}
WRITES = {
    "steps": (
        Change("empty", EMPTY, "", (), "/plain", ("blank.txt",)),
        Change("normalize", COPY, "archive/item///", ("payload.txt",), "plain///", ("Cafe\u0301.txt",), user=WRITER),
        Change("copy-batch", COPY, "/plain", ("Café.txt", "blank.txt"), "/plain", ("Café.txt", "copy.txt"),
               user=WRITER, actual=("Café (1).txt", "copy.txt"), flags=(0, 1)),
        Change("move-batch", MOVE, "/plain", ("Café (1).txt", "copy.txt"), "/team", ("new.txt", "target.txt")),
        Change("overwrite", MOVE, "/plain", ("Café.txt",), "/team", ("target.txt",), replace=1, flags=(0, 1)),
        Change("subtree", COPY, "/", ("archive",), "/plain", ("backup",), user=WRITER),
    ),
    "after_restart": (
        Change("copy-into-view", COPY, "/team", ("new.txt",), "/", ("from-origin.txt",), dst="doc", user=WRITER,
               merge_desc='Added or modified "from-origin.txt".\n'),
        Change("copy-from-view", COPY, "/", ("payload.txt",), "/plain", ("from-view.txt",), src="doc", user=WRITER),
        Change("move-into-view", MOVE, "/plain", ("from-view.txt",), "/", ("to-view.txt",), dst="doc",
               merge_desc='Added or modified "to-view.txt".\n'),
        Change("move-from-view", MOVE, "/", ("to-view.txt",), "/plain", ("to-origin.txt",), src="doc",
               merge_desc='Deleted "to-view.txt".\n'),
        Change("rename-file", MOVE, "/", ("from-origin.txt",), "/", ("renamed.txt",), src="doc", dst="doc",
               merge_desc='Renamed "from-origin.txt".\n'),
        Change("move-share", MOVE, "/archive", ("item",), "/team", ("relay",), rename=True),
    ),
    "after_c_handoff": (
        Change("C-copy", COPY, "/", ("renamed.txt",), "/plain", ("handoff.txt",), src="doc"),
        Change("C-move", MOVE, "/plain", ("blank.txt",), "/", ("takeover.txt",), dst="doc",
               merge_desc='Added or modified "takeover.txt".\n'),
    ),
    "verify": (),
}


def failures():
    malformed = "Load filenames to json failed"
    for method, verb in ((COPY, "copy"), (MOVE, "move")):
        template = Change("", method, "/archive/item", ("payload.txt",), "/plain", ("out.txt",)).request()

        def bad(name, values, message, code=503):
            req = template.copy()
            for index, value in values.items():
                req[index] = value
            return (verb + "-" + name, req, {"ret": None, "err_code": code, "err_msg": message})

        for i in (1, 2, 3, 4, 5, 6, -3):
            yield bad("null-" + str(i), {i: None}, "Argument should not be null")
        yield bad("null-first", {1: "bad", 6: None}, "Argument should not be null")
        yield bad("bad-id", {1: "bad", 3: "oops"}, "Invalid repo id")
        yield bad("bad-dst", {4: "bad"}, "Invalid repo id")
        yield bad("missing-repo", {1: create.MISSING, 3: "oops"}, "Invalid repo")
        yield bad("missing-dst", {4: create.MISSING, 6: "oops"}, "Invalid repo")
        yield bad("json", {3: "oops"}, malformed)
        yield bad("empty-array", {3: "[]"}, malformed)
        yield bad("object", {6: "{}"}, malformed)
        yield bad("non-string", {6: '["ok", 1]'}, malformed)
        yield bad("count", {3: '["missing", ""]'}, "The number of files in the parameters does not match")
        yield bad("subdir", {2: "/", 3: '["archive"]', 5: "/archive/item"},
                  f"Can not {verb} directory to its subdirectory", 500)
        yield bad("view-subdir", {2: "/", 3: '["archive"]', 4: "$doc", 5: "/"},
                  f"Can not {verb} directory to its subdirectory", 500)
        yield bad("src-dir", {2: "/missing", 3: '[""]'}, "Path does not exists /missing", 516)
        yield bad("src-empty", {3: '[""]'}, "Empty src_filenames")
        yield bad("src-missing", {3: '["payload.txt", "absent"]', 6: '["", "b"]'}, "File absent does not exist")
        yield bad("dst-empty", {6: '[""]'}, "Empty dst_filenames")
        if method == MOVE:
            yield bad("dst-dir", {5: "/missing"}, "move file failed")
        else:
            yield bad("dst-dir", {5: "/missing"}, "Failed to cp file", 500)
        yield bad("dst-view-dir", {4: "$doc", 5: "/missing"}, "Failed to cp file", 500)


def immediate(before, actual, state, commits):
    """直接提交必须已发布。合并先更新分支，后更新摘要和基准。共享目录改名先更新映射。"""
    expected = deepcopy(before)
    for alias, v in state.views.items():
        rid = v["repo"]
        head = target(actual, "Branch", rid)[3]
        versions = [(target(before, "RepoSize", rid)[2:], target(before, "RepoFileCount", rid)[2])]
        for c in commits:
            if c["alias"] != alias:
                continue
            if not c["automatic"]:
                target(expected, "Branch", rid)[3] = c["head"]
                info = target(expected, "RepoInfo", rid)
                info[3], info[6] = c["ctime"], c["creator"]
            if c["description"] != obj.RENAME and head != target(before, "Branch", rid)[3]:
                versions.append(([c["size"], c["head"]], c["file_count"]))
            if c["head"] == head:
                break
        stats = (target(actual, "RepoSize", rid)[2:], target(actual, "RepoFileCount", rid)[2])
        require(stats in versions, f"{alias} 即时大小、统计头或文件数不符")
        target(expected, "RepoSize", rid)[2:] = stats[0]
        target(expected, "RepoFileCount", rid)[2] = stats[1]
    if commits[-1]["automatic"]:
        order = ["Branch", "RepoInfo", "VirtualRepo"]
        if commits[-1]["description"] == obj.RENAME:
            order = ["VirtualRepo", "Branch", "RepoInfo"]
        for table in order:
            if expected == actual:
                return
            expected[table] = state.rows[table]
    elif len(commits) == 3 and commits[1]["automatic"]:
        # 回写先发布时同步删除也已完成，但回写线程可能还没有更新基准。
        if expected == actual:
            return
        expected["VirtualRepo"] = state.rows["VirtualRepo"]
    require(expected == actual, "即时业务行、主键或异步发布次序不符")


class Session(paths.Session):
    def __init__(self, api, state, server, db, phase, cases, *, force_race=False):
        super().__init__(api, state, server, db, phase, cases)
        self.before = deepcopy(state.views)
        self.force_race = force_race
        require(fx.poll(server, db) == state.rows, f"{phase} 启动后业务行发生变化")

    def check(self, checks):
        calls = self.batch([request for _, request, _ in checks])
        for (name, _, expected), call in zip(checks, calls, strict=True):
            require(call["text"] == first.compact(expected), f"{name} 响应原文不符，实际 {call['text']!r}")
            self.record(name, call, expected)
        require(fx.poll(self.server, self.db) == self.state.rows, "回读或失败请求改变业务行")

    def errors(self):
        self.check([*failures(), ("errors-drained", POP, {"ret": None})])
        delta = self.server.run(HERE / "virtual_merge_probe.py", self.state.files)
        require(not delta["added"], "错误请求写入对象")

    def events(self, change, commits, returned, end):
        origin = [c for c in commits if c["alias"] == "origin"]
        *calls, empty = self.batch([POP] * (len(origin) + 1))
        events = []
        for i, (c, call) in enumerate(zip(origin, calls, strict=True)):
            msg = dict(msg_type="repo-update", repo_id=self.state.origin, commit_id=c["head"])
            notice = json.loads(call["text"])["ret"]
            require(isinstance(notice, dict) and set(notice) == {"content", "ctime"}, "来源事件缺失或字段不符")
            start = max(c["ctime"], events[-1]["ctime"]) if events else c["ctime"]
            stamp = sql.in_window(notice["ctime"], (start, end if c["automatic"] else returned))
            self.record(f"{change.name}-event-{i}", call, {"content": json.dumps(msg), "ctime": stamp},
                        ("content", "ctime"))
            events.append({**msg, "ctime": stamp})
        self.record(change.name + "-drained", empty, {"ret": None})
        return events

    def write(self, change):
        state = self.state
        before = deepcopy(state.rows)
        force = self.force_race and change.into_view
        if force:
            call, = runpy.run_path(str(HERE / "local_transfer_lock.py"))["batch"](self, change)
        else:
            call, = self.batch([change.request()])
        expected = {"ret": 0} if change.method == EMPTY else RESULT
        require(call["text"] == first.compact(expected), f"{change.name} 响应原文不符，实际 {call['text']!r}")
        self.record(change.name, call, expected)
        initial = rows = fx.poll(self.server, self.db)
        deadline = time.monotonic() + 30
        while waiting := state.pending(change, rows):
            require(time.monotonic() < deadline, f"{change.name} 未收敛 {waiting}")
            time.sleep(1 if self.db is None else 0.12)
            rows = fx.poll(self.server, self.db)
        delta = self.server.run(HERE / "virtual_merge_probe.py", state.files)
        state.receive(delta["added"])
        commits = state.apply(change, rows, call["window"], delta["time"])
        if force:
            require(commits[-1].get("new_merge") == 1 and "second_parent" in commits[-1],
                    f"{change.name} 未触发双亲提交")
        immediate(before, initial, state, commits)
        diff = [table for table in rows if rows[table] != state.rows[table]]
        require(not diff, f"{change.name} 收敛后的业务行不符，涉及 {diff}")
        events = self.events(change, commits, call["window"][1], delta["time"])
        self.updates.append(dict(name=change.name, method=change.method, src=change.src, dst=change.dst,
                                 window=call["window"], end=delta["time"], commits=commits, events=events,
                                 views=deepcopy(state.views), added=sorted(delta["added"]),
                                 immediate_sha256=self.api.digest(initial), rows_sha256=self.api.digest(rows)))

    def readback(self, label, moved=False, takeover=False):
        state = self.state
        checks = []

        def add(name, req, ret):
            checks.append((label + "-" + name, req, {"ret": ret}))

        add("drained", POP, None)
        for alias, v in state.views.items():
            rid = "$" + alias
            add(alias + "-size", ["seafile_server_repo_size", rid], v["size"])
            if alias != "origin":
                add(alias + "-reader", ["check_permission", rid, share.READER], "r")
                add(alias + "-group", ["check_permission", rid, paths.MEMBER], "rw")
        add("blocks", ["seafile_list_file_blocks", "$doc", fx.FILE, 0, -1], obj.v1.sha1(fx.SAMPLE.read_bytes()) + "\n")
        items = {
            "/archive/item/payload.txt": None if moved else fx.FILE,
            "/team/relay/payload.txt": fx.FILE if moved else None,
            "/team/new.txt": fx.FILE, "/team/target.txt": fx.FILE, "/plain/backup/item/payload.txt": fx.FILE,
            "/plain/Café.txt": None, "/plain/copy.txt": None, "/plain/from-view.txt": None,
            "/plain/to-origin.txt": fx.FILE if moved else None, "/plain/handoff.txt": fx.FILE if takeover else None,
            "/plain/blank.txt": None if takeover else obj.v1.ZERO,
        }
        for path, oid in items.items():
            add("origin" + path, [first.LOOKUP, "$origin", path], oid)
        for name, oid in (("payload.txt", fx.FILE), ("renamed.txt", fx.FILE if moved else None),
                          ("from-origin.txt", None), ("to-view.txt", None),
                          ("takeover.txt", obj.v1.ZERO if takeover else None)):
            for alias, prefix in (("doc", ""), ("origin", state.views["doc"]["path"])):
                add(alias + "-file-" + name, [first.LOOKUP, "$" + alias, prefix + "/" + name], oid)
        self.check(checks)

    def run(self):
        if self.phase == "steps":
            self.errors()
        else:
            self.readback("before", self.phase in PHASES[2:], self.phase == "verify")
        for change in WRITES[self.phase]:
            self.write(change)
        if self.phase != "verify":
            self.readback("after", self.phase != "steps", self.phase == "after_c_handoff")

    def export(self, root):
        state = self.state
        self.server.stop_and_export(root)
        require(sql.stopped(self.api, root, self.db) == (state.rows, state.other, state.counters),
                "停服后业务表、主键、模式或其它数据不符")
        require(create.files(self.api, root) == state.files, "停服后提交、目录、文件或块不符")
        return dict(storage=share.data.storage(self.api, root), before=self.before, views=deepcopy(state.views),
                    writes=self.updates, rows_sha256=self.api.digest(state.rows), other_sha256=state.other,
                    counters_sha256=self.api.digest(state.counters), frames_sha256=self.api.digest(self.frames))


def run_copy(api, seed, programs, factory, *, force_race=False):
    with TemporaryDirectory(prefix="local-transfer-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            db.restore(seed.snapshot)
            report["mysql_uuid"] = paths.check_mysql(api, db, seed.info)
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "复用造数 MySQL")
        state = obj.State(seed)
        require(sql.stopped(api, current, db) == (seed.rows, seed.other, seed.counters)
                and create.files(api, current) == seed.files, "未还原同一份停服输入")
        report["input_sha256"] = api.digest([share.database(api, current, db), seed.info["storage"]])
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db) as server:
                report["processes"].append(fx.identify(api, server, db, programs, original))
                session = Session(api, state, server, db, phase, report["cases"], force_race=force_race)
                session.run()
                report["phases"][phase] = session.export(after)
            current = after
        return report


def compare(api, backend, seed, copies):
    source = seed.info
    order = [phase for phase, count in zip(PHASES, LENGTHS, strict=True) for _ in range(count)]
    require(len(source["cases"]) == 12, "造数调用不完整")
    for copy in copies:
        require([c["phase"] for c in copy["cases"]] == order, "四阶段协议调用不完整")
        phases = copy["phases"]
        require(tuple(phases) == PHASES and len(copy["processes"]) == len(PHASES)
                and copy["input_sha256"] == api.digest([source["database_sha256"], source["storage"]]),
                "输入不符或阶段缺失")
        before = source["views"]
        for phase, row in phases.items():
            require(row["before"] == before and
                    [w["name"] for w in row["writes"]] == [w.name for w in WRITES[phase]],
                    "重启、接管未沿用停服状态或漏执行写入")
            before = row["views"]
        require(all(phases["after_c_handoff"][k] == phases["verify"][k] for k in
                    ("storage", "views", "rows_sha256", "other_sha256", "counters_sha256")),
                "原版重启后对象、表或基准不符")
    return cc.compare(api, copies, {"backend": backend, "container": source["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None, force_race=False):
    require(not force_race or backend == "mysql", "强制双亲回放仅支持 MySQL")
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    require(replay.file_sha256(fx.SAMPLE) == fx.PAYLOAD, "v6 文件摘要不符")
    programs = {}
    with TemporaryDirectory(prefix="local-transfer-") as tmp:
        seed = paths.prepare(replay, backend, Path(tmp), programs, sql_dir)
        seed.info["views"] = obj.State(seed).views
        copies = [run_copy(replay, seed, programs, None, force_race=force_race) for _ in range(2)]
        digest = compare(replay, backend, seed, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, programs, candidate, force_race=force_race))
            compare(replay, backend, seed, copies)
        cases = copies[0]["cases"]
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": seed.info, "calls": len(cases), "cases": cases, "sha256": digest,
                "errors": sum(c["error"] is not None for c in cases),
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
