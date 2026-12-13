"""从同端 C 构造的分叉快照验证双向合并、嵌套传播、重启和 C 接管。"""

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
obj = SimpleNamespace(**runpy.run_path(str(HERE / "virtual_merge_objects.py")))
create, fx, first, v1, sql = obj.create, obj.fx, obj.first, obj.v1, obj.sql
share, cc, require, target = create.share, create.cc, create.require, create.target
PHASES, step = create.PHASES, create.step
LENGTHS = (30, 62, 66, 30)
POP = ["pop_event", "seaf_server.event"]
INVALID_BASE = "a" * 40


@dataclass(frozen=True)
class Write:
    name: str
    alias: str
    path: str
    data: bytes
    forward: tuple = ()
    method: str = first.POST
    both: bool = False
    noop: bool = False
    missing: bool = False

    @property
    def user(self):
        return v1.OWNER if self.alias == "origin" else obj.WRITER

    @property
    def changed(self):
        return () if self.noop or self.missing else (self.alias, *self.forward)

    def item(self):
        parent, leaf = self.path.rsplit("/", 1)
        req = [self.method, "$" + self.alias, v1.INPUT, parent or "/", leaf, self.user]
        if self.method == obj.PUT:
            req.append(None)
            if self.missing:
                return create.failure(self.name, req, "file does not exist")
            return step(self.name, req, obj.file_id(self.data))
        return step(self.name, req)


SETUP = (
    Write("C-origin-edit", "origin", "/archive/item/payload.txt", b"ORIGIN", method=obj.PUT),
    Write("C-origin-add", "origin", "/archive/item/local.txt", b"LOCAL"),
    Write("C-view-add", "archive", "/item/remote.txt", b"REMOTE"),
    Write("C-team-add", "origin", "/team/alpha.txt", b"ALPHA"),
)
WRITES = {
    "steps": (
        Write("conflict", "archive", "/item/payload.txt", b"VIRTUAL", ("origin",), obj.PUT, both=True),
        Write("unrelated", "origin", "/rejected/outside.txt", b"OUTSIDE"),
        Write("put-missing", "archive", "/item/missing.txt", b"MISSING", method=obj.PUT, missing=True),
        Write("put-unchanged", "archive", "/item/payload.txt", b"ORIGIN", method=obj.PUT, noop=True),
    ),
    "after_restart": (
        Write("disjoint", "virtual", "/beta.txt", b"BETA", ("origin",), both=True),
        Write("from-origin", "origin", "/team/team.txt", b"TEAM", ("virtual",)),
        Write("from-nested", "nested", "/child.txt", b"CHILD", ("origin", "virtual")),
        Write("from-parent-view", "virtual", "/nested/child.txt", b"CHANGED", ("origin", "nested"), obj.PUT),
    ),
    "after_c_handoff": (
        Write("C-edit-origin", "origin", "/team/team.txt", b"C-TEAM", ("virtual",), obj.PUT),
        Write("C-add-nested", "nested", "/takeover.txt", b"C-CHILD", ("origin", "virtual")),
    ),
    "verify": (),
}


def pending(change, state, rows):
    """只轮询表，不重复写入。统计按 RepoSize.head_id 判断进度，随后逐行核对两张表。"""
    waiting = []
    for alias in change.changed:
        v = state.views[alias]
        rid = v["repo"]
        head = target(rows, "Branch", rid)[3]
        if head == v["head"]:
            waiting.append(alias + ".Branch")
        if target(rows, "RepoSize", rid)[3] != head:
            waiting.append(alias + ".RepoSize")
        if alias != "origin" and "origin" in change.changed:
            if target(rows, "VirtualRepo", rid)[4] != target(rows, "Branch", state.origin)[3]:
                waiting.append(alias + ".base_commit")
    return waiting


def publication_steps(expected, state, commits):
    """逐次发布。Branch 先于 RepoInfo，两个库都发布完成后才移动视图基准。"""
    if not commits:
        yield
        return
    direct = commits[0]["alias"]
    for index, commit in enumerate(commits):
        alias = commit["alias"]
        rid = state.views[alias]["repo"]
        target(expected, "Branch", rid)[3] = commit["head"]
        if index:
            yield
        info = target(expected, "RepoInfo", rid)
        info[3], info[6] = commit["ctime"], commit["creator"]
        yield
        if alias != direct:
            view = direct if alias == "origin" else alias
            repo = state.views[view]["repo"]
            target(expected, "VirtualRepo", repo)[4] = target(expected, "Branch", state.origin)[3]
            yield


def immediate(before, rows, state, commits):
    """只接受已完成直接写入的发布序列前缀，统计可滞后于已发布的分支。"""
    expected = deepcopy(before)
    for alias, view in state.views.items():
        changes = [c for c in commits if c["alias"] == alias]
        if not changes:
            continue
        rid = view["repo"]
        # 两张统计表由同一事务更新，不能混用版本或引用尚未发布的提交。
        head = target(rows, "Branch", rid)[3]
        versions = [(target(before, "RepoSize", rid)[2:], target(before, "RepoFileCount", rid)[2])]
        if head != target(before, "Branch", rid)[3]:
            for c in changes:
                versions.append(([c["size"], c["head"]], c["file_count"]))
                if c["head"] == head:
                    break
        stats = (target(rows, "RepoSize", rid)[2:], target(rows, "RepoFileCount", rid)[2])
        require(stats in versions, f"{alias} 即时统计头、大小与文件数不匹配")
        target(expected, "RepoSize", rid)[2:] = stats[0]
        target(expected, "RepoFileCount", rid)[2] = stats[1]
    require(any(expected == rows for _ in publication_steps(expected, state, commits)),
            "即时快照与分支、库信息及合并基准的发布顺序不符")


class Session:
    def __init__(self, api, server, db, state, phase, cases):
        self.api, self.server, self.db = api, server, db
        self.state, self.phase, self.cases = state, phase, cases
        self.frames, self.writes = [], []
        self.before = deepcopy(state.views)
        identity = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
        server.run(HERE / "repo_create_probe.py", {**identity, "client_sha256": fx.CLIENT_SHA256,
                                                  "requests": [], "queries": {}})
        require(fx.poll(server, db) == state.rows, f"{phase} 启动后业务表不符")

    def call(self, items, content=None):
        requests = cc.substitute([i["request"] for i in items], self.state.symbols)
        result = self.server.run(HERE / "first_file_probe.py", {
            "pid": self.server.evidence["pid"], "requests": requests, "queries": {},
            "input": content.hex() if content else None,
        })
        calls = result["calls"]
        require([c["request"] for c in calls] == [self.api.digest(r) for r in requests], "原客户端请求不符")
        for c in calls:
            self.frames.append([c["request"], hashlib.sha256(c["text"].encode()).hexdigest(),
                                self.api.digest(c["typed"])])
        return calls

    def record(self, item, call):
        self.cases.append(create.record(self.api, self.phase, item, self.state.symbols, {**call, "inspect": {}}))

    def read(self, items):
        for item, call in zip(items, self.call(items), strict=True):
            self.record(item, call)
        require(fx.poll(self.server, self.db) == self.state.rows, "读回期间业务行发生变化")

    def base(self, alias, value):
        item = step(self.phase + "-base-" + alias, [create.BASE, "$" + alias, value])
        call, = self.call([item])
        self.record(item, call)
        self.state.set_base(alias, cc.substitute(value, self.state.symbols))
        require(fx.poll(self.server, self.db) == self.state.rows, "设置基准后业务表不符")

    def events(self, change, commits, end):
        events = []
        items = []
        if "origin" in change.changed:
            items.append(step(change.name + "-event", POP, "$event"))
        items.append(step(change.name + "-drained", POP, None))
        for item, call in zip(items, self.call(items), strict=True):
            if item["raw"]["ret"]:
                origin, = [c for c in commits if c["alias"] == "origin"]
                stamp = json.loads(call["text"])["ret"]["ctime"]
                sql.in_window(stamp, [origin["ctime"], end])
                msg = {"msg_type": "repo-update", "repo_id": self.state.origin, "commit_id": origin["head"]}
                self.state.symbols["event"] = {"content": json.dumps(msg), "ctime": stamp}
                events.append({**msg, "ctime": stamp})
            self.record(item, call)
        require(fx.poll(self.server, self.db) == self.state.rows, f"{change.name} 取事件后业务行发生变化")
        return events

    def write(self, change):
        state = self.state
        item = change.item()
        call, = self.call([item], change.data)
        self.record(item, call)
        before = deepcopy(state.rows)
        initial = rows = fx.poll(self.server, self.db)
        deadline = time.monotonic() + 30
        while waiting := pending(change, state, rows):
            require(time.monotonic() < deadline, f"{change.name} 等待超时，未收敛 {waiting}")
            # C 每秒调度合并。保留首次即时采样，后续减少 SQLite 读事务与后台 COMMIT 争锁。
            time.sleep(1 if self.db is None else 0.12)
            rows = fx.poll(self.server, self.db)
        delta = self.server.run(HERE / "virtual_merge_probe.py", state.files)
        state.receive(delta["added"])
        commits = state.apply(change, rows, call["window"], delta["time"]) if change.changed else []
        require(not state.unchecked, f"{change.name} 存在额外对象 {sorted(state.unchecked)}")
        immediate(before, initial, state, commits)
        diff = [k for k in rows if state.rows[k] != rows[k]]
        require(not diff, f"{change.name} 收敛后业务行不符，涉及 {diff}")
        events = self.events(change, commits, delta["time"])
        self.writes.append(dict(name=change.name, alias=change.alias, window=call["window"], end=delta["time"],
                                commits=commits, views=deepcopy(state.views), events=events,
                                immediate_sha256=self.api.digest(initial), rows_sha256=self.api.digest(rows),
                                added=sorted(delta["added"])))

    def export(self, root):
        state = self.state
        self.server.stop_and_export(root)
        require(sql.stopped(self.api, root, self.db) == (state.rows, state.other, state.counters),
                "停服后业务表、主键、模式或其它数据不符")
        require(create.files(self.api, root) == state.files, "停服后提交、目录、文件或块不符")
        return dict(storage=share.data.storage(self.api, root), before=self.before, views=deepcopy(state.views),
                    writes=self.writes, rows_sha256=self.api.digest(state.rows), other_sha256=state.other,
                    counters_sha256=self.api.digest(state.counters), frames_sha256=self.api.digest(self.frames))


def readback(session, label, *, team=False, takeover=False):
    items = [step(label + "-drained", POP, None)]

    def lookup(name, alias, path, content):
        oid = obj.file_id(content) if content else None
        items.append(step(label + "-" + name, [first.LOOKUP, "$" + alias, path], oid))

    for alias, prefix, conflict in (("archive", "/item/", "$conflict"),
                                    ("origin", "/archive/item/", "$source_conflict")):
        lookup(alias + "-original", alias, prefix + "payload.txt", b"ORIGIN")
        lookup(alias + "-copy", alias, conflict, b"VIRTUAL")
        lookup(alias + "-local", alias, prefix + "local.txt", b"LOCAL")
        lookup(alias + "-remote", alias, prefix + "remote.txt", b"REMOTE")
    lookup("outside", "origin", "/rejected/outside.txt", b"OUTSIDE")
    lookup("outside-hidden", "archive", "/outside.txt", None)
    lookup("unrelated", "virtual", "/item/payload.txt", None)
    lookup("origin-alpha", "origin", "/team/alpha.txt", b"ALPHA")
    lookup("virtual-alpha", "virtual", "/alpha.txt", b"ALPHA" if team else None)
    items.append(step(label + "-conflict-block", ["seafile_list_file_blocks", "$archive",
                                                obj.file_id(b"VIRTUAL"), 0, -1], v1.sha1(b"VIRTUAL") + "\n"))
    if team:
        for alias, prefix in (("origin", "/team/"), ("virtual", "/")):
            lookup(alias + "-beta", alias, prefix + "beta.txt", b"BETA")
            lookup(alias + "-team", alias, prefix + "team.txt", b"C-TEAM" if takeover else b"TEAM")
        for alias, prefix in (("origin", "/team/nested/"), ("virtual", "/nested/"), ("nested", "/")):
            lookup(alias + "-child", alias, prefix + "child.txt", b"CHANGED")
            lookup(alias + "-next", alias, prefix + "takeover.txt", b"C-CHILD" if takeover else None)
        lookup("parent-hidden", "nested", "/team.txt", None)
    for alias, view in session.state.views.items():
        items.append(step(label + "-size-" + alias, ["seafile_server_repo_size", "$" + alias], view["size"]))
    session.read(items)


def restore(api, seed, db):
    if db is not None:
        db.restore(seed.snapshot)
        uuid = db.query("SELECT @@server_uuid")
        require(uuid not in seed.info.get("mysql_uuids", [seed.info["mysql_uuid"]])
                and api.docker("inspect", "--format", "{{.Image}}", db.container_id) == seed.info["mysql_image"],
                "MySQL 与造数实例重复或镜像不符")
        return uuid


def prepare(api, backend, tmp, programs, sql_dir):
    seed = create.prepare(api, backend, tmp, programs, create.plan(), sql_dir)
    info, root = seed.info, tmp / "fork"
    root.mkdir()
    with cc.sandbox(api, seed.snapshot) as db:
        uuid = restore(api, seed, db)
        if db:
            info.update(mysql_uuids=[info["mysql_uuid"], uuid], mysql_uuid=uuid)
        with api.CServer(seed.root, db) as server:
            process = fx.identify(api, server, db, programs, True)
            require(process["container"] != info["process"]["container"], "原版造数容器重复")
            info["processes"] = [info["process"], process]
            published = create.State(seed)
            for alias in ("virtual", "nested", "archive"):
                item = step("C-create-" + alias, [create.CREATE, "$origin", obj.PATHS[alias],
                                                alias, alias + " desc", v1.OWNER, None], "$" + alias)
                item["capture"] = alias
                request, call = create.probe(api, server, db, item, published.symbols)
                info["cases"].append(create.record(api, "c_setup", item, published.symbols, call))
                prior = deepcopy(published.rows)
                published.publish(alias, request, call)
                fx.settled(server, db, prior, published.rows, call["rows"], item["name"])
            state = obj.State(seed, published)
            setup = Session(api, server, db, state, "c_setup", info["cases"])
            # 用原版允许的缺失基准暂缓两处合并。停服后任务不跨进程，分别在下两个阶段恢复基准。
            for alias in ("archive", "virtual"):
                setup.base(alias, INVALID_BASE)
            for change in SETUP:
                setup.write(change)
            info.update(setup.export(root))
        snapshot = db.snapshot() if db else None
        info["base_parent"] = info.pop("parent")
        info["base_roots"] = info.pop("roots")
        info.update(base=state.symbols["origin_head"], head=state.views["origin"]["head"],
                    database_sha256=hashlib.sha256(snapshot).hexdigest() if db else share.database(api, root, db))
        return SimpleNamespace(root=root, snapshot=snapshot, info=info, state=state)


def exercise(session):
    phase = session.phase
    if phase == "steps":
        session.base("archive", "$origin_head")
    elif phase == "after_restart":
        readback(session, "restart")
        session.base("virtual", "$origin_head")
    elif phase == "after_c_handoff":
        readback(session, "C-reopens", team=True)
    for change in WRITES[phase]:
        session.write(change)
    readback(session, phase, team=phase != "steps", takeover=phase in PHASES[2:])


def run_copy(api, seed, programs, factory, observe=None):
    with TemporaryDirectory(prefix="merge-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            report["mysql_uuid"] = restore(api, seed, db)
        state = deepcopy(seed.state)
        require(sql.stopped(api, current, db) == (state.rows, state.other, state.counters)
                and create.files(api, current) == state.files, "未还原同端数据库或对象快照")
        report["input_sha256"] = api.digest([share.database(api, current, db), seed.info["storage"]])
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            instance = make(current, db)
            capture = observe(api, instance, "virtual", phase) if observe else None
            with instance as server:
                report["processes"].append(fx.identify(api, server, db, programs, original))
                session = Session(api, server, db, state, phase, report["cases"])
                if capture:
                    capture.start()
                exercise(session)
                if capture:
                    report.setdefault("notifications", {})[phase] = capture.virtual(session.writes)
                report["phases"][phase] = session.export(after)
            current = after
        return report


def compare(api, backend, seed, copies):
    source = seed.info
    order = [phase for phase, count in zip(PHASES, LENGTHS, strict=True) for _ in range(count)]
    require(len(source["cases"]) == 21, "造数调用不完整")
    for copy in copies:
        require([c["phase"] for c in copy["cases"]] == order, "四阶段协议调用不完整")
        phases = copy["phases"]
        require(tuple(phases) == PHASES and len(copy["processes"]) == len(PHASES)
                and all(p["container"] != source["processes"][-1]["container"] for p in copy["processes"])
                and copy["input_sha256"] == api.digest([source["database_sha256"], source["storage"]]),
                "实例重复、输入不符或阶段缺失")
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


def run(replay, backend, candidate=None, *, sql_dir=None, observe=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    require(replay.file_sha256(fx.SAMPLE) == fx.PAYLOAD, "v6 文件摘要不符")
    programs = {}
    with TemporaryDirectory(prefix="virtual-merge-") as tmp:
        seed = prepare(replay, backend, Path(tmp), programs, sql_dir)
        copies = [run_copy(replay, seed, programs, None, observe) for _ in range(2)]
        digest = compare(replay, backend, seed, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, programs, candidate, observe))
            compare(replay, backend, seed, copies)
        cases = copies[0]["cases"]
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": seed.info, "calls": len(cases), "cases": cases, "sha256": digest,
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
