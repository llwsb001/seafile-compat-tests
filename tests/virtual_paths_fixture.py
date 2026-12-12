"""共享目录变更。两份独立的原版自比后，允许候选执行相同请求并交还 C。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path, PurePosixPath
import runpy
import shutil
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "virtual_paths_rows.py")))
rpc = SimpleNamespace(**runpy.run_path(str(HERE / "read_rpc_matrix.py")))
fx, create, sql, target, require = model.fx, model.create, model.sql, model.target, model.require
share, cc, first, PHASES = fx.share, fx.cc, fx.first, fx.PHASES
RENAME, DELETE, MOVE = model.RENAME, model.DELETE, model.MOVE
POP = ["pop_event", "seaf_server.event"]
GET, PERSONAL, GROUP = "seafile_get_repo", "get_shared_repo_by_path", "get_group_shared_repo_by_path"
MEMBER = "member@example.test"
CHANGES = (
    ("direct", RENAME, "/archive/item", "/archive/docs"),
    ("empty", RENAME, "/team/nested", "/team/renamed"),
    ("ancestor", RENAME, "/archive", "/shelf"),
    ("delete-parent", DELETE, "/shelf/sibling", None),
    ("delete-view", DELETE, "/team/renamed", None),
    ("unrelated", RENAME, "/plain", "/unused"),
)
HANDOFF = ("move", MOVE, "/shelf/docs", "/team/relay")


def setup_steps():
    steps = create.plan()["c_setup"][:2]
    for path in ("archive/item", "archive/sibling/deeper", "plain"):
        steps.append(fx.step("C-mkdir-" + path, ["seafile_mkdir_with_parents", "$origin", "/", path, "$owner"]))
    steps.append(fx.step("C-write", [first.POST, "$origin", fx.v1.INPUT, "/archive/item", "payload.txt", "$owner"]))
    for alias, path in model.PATHS.items():
        view = "$" + alias
        steps += [
            {**fx.step("C-user-" + alias, ["share_subdir_to_user", "$origin", path, "$owner",
                                           share.READER, "r", ""], view), "capture": alias},
            fx.step("C-group-" + alias, ["share_subdir_to_group", "$origin", path, "$owner", 2, "rw", ""], view),
        ]
    return steps


def check_mysql(api, db, info):
    require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == info["mysql_image"],
            "MySQL 镜像与初始化时不一致")
    return db.query("SELECT @@server_uuid")


def prepare(api, backend, tmp, programs, sql_dir):
    base, root = tmp / "v2", tmp / "source"
    base.mkdir()
    root.mkdir()
    if backend == "mysql" and sql_dir is None:
        sql_dir = fx.mysql_scripts(api, tmp)
    snapshot, info = share.data.prepare(api, backend, base, "granted", sql_dir)
    info.update(cases=[], v2_manifest=share.data.MANIFEST, v6=[create.REQUESTS, create.EXPECTED],
                payload_sha256=fx.PAYLOAD)
    symbols, history, windows = {"owner": share.OWNER}, [], {}
    with cc.sandbox(api, snapshot) as db:
        if db:
            db.restore(snapshot)
            info["mysql_uuid"] = check_mysql(api, db, info)
        with api.CServer(base, db) as server:
            info["process"] = fx.identify(api, server, db, programs, True)
            for item in setup_steps():
                req, call = fx.probe(api, server, db, item, symbols)
                info["cases"].append(create.record(api, "c_setup", item, symbols, call))
                rows = call["rows"]
                if req[0] == "share_subdir_to_group":
                    continue
                alias = item.get("capture", "origin")
                rid = symbols[alias]
                head = target(rows, "Branch", rid)[3]
                if alias == "origin":
                    history.append((head, call["window"]))
                    if req[0] != first.POST:
                        continue
                windows[alias] = call["window"]
                count = int(alias in ("origin", "doc"))
                deadline = time.monotonic() + 30
                while not (any(r[1:] == [rid, 69 * count, head] for r in rows["RepoSize"])
                           and any(r[1:] == [rid, count] for r in rows["RepoFileCount"])):
                    require(time.monotonic() < deadline, f"{alias} 原版造数统计未收敛")
                    time.sleep(0.1)
                    rows = fx.poll(server, db)
            server.stop_and_export(root)
        actual, other, keys = sql.stopped(api, root, db)
        require(actual == rows, "造数停服后业务数据变化")
        info.update(storage=share.data.storage(api, root), database_sha256=share.database(api, root, db),
                    rows_sha256=api.digest(rows), other_sha256=other, counters_sha256=api.digest(keys))
        seed = SimpleNamespace(root=root, snapshot=db.snapshot() if db else None, info=info, symbols=symbols,
                               rows=rows, other=other, counters=keys, files=create.files(api, root))
        model.validate_seed(seed, history, windows)
        info["views"] = model.State(seed).views()
        return seed


def request(method, old, new):
    src = PurePosixPath(old)
    if method == DELETE:
        return [method, "$origin", str(src.parent), json.dumps([src.name]), "$owner"]
    dst = PurePosixPath(new)
    if method == RENAME:
        require(src.parent == dst.parent, "改名不能跨目录")
        return [method, "$origin", str(src.parent), src.name, dst.name, "$owner"]
    require(method == MOVE, "未知路径变更")
    return [method, "$origin", str(src.parent), json.dumps([src.name]), "$origin", str(dst.parent),
            json.dumps([dst.name]), 0, "$owner", 0, 1]


def ready(rows, state, old, new, method, head):
    if method in (DELETE, MOVE) and target(rows, "RepoSize", state.origin)[3] != head:
        return False
    for alias, path in state.paths.items():
        if path != old and not path.startswith(old + "/"):
            continue
        rid = state.ids[alias]
        if not new:
            if not any(r[1] == rid for r in rows["GarbageRepos"]):
                return False
        elif (target(rows, "VirtualRepo", rid)[3:] != [new + path[len(old):], head]
              or (path == old and target(rows, "RepoInfo", rid)[2] != PurePosixPath(new).name)):
            return False
    return True


def repo_fields(state, alias, method):
    obj, rid = state.commits[alias], state.ids[alias]
    view = alias != "origin"
    full = method == GET
    count = int(alias in ("origin", "doc"))
    fields = {"id": rid, "repo-id": rid, "store-id": state.origin, "is-virtual": view,
              "origin-repo-id": state.origin if view else None, "origin-path": state.paths.get(alias),
              "name": obj["repo_name"], "repo-name": obj["repo_name"], "head-cmmt-id": obj["commit_id"],
              "last-modify": obj["ctime"], "last-modified": obj["ctime"], "last-modifier": share.OWNER,
              "size": 69 * count, "file-count": count if full else 0}
    mask = ("id", "repo-id", "store-id", "origin-repo-id", "head-cmmt-id", "last-modify", "last-modified")
    if full:
        fields.update(root=obj["root_id"], desc=obj["repo_desc"])
        fields["repo-desc"] = obj["repo_desc"]
        mask += ("root",)
    else:
        personal = method == PERSONAL
        fields.update({"origin-repo-name": model.TITLE, "permission": "r" if personal else "rw",
                       "user": share.OWNER, "group-id": 0 if personal else 2,
                       "share-type": "personal" if personal else "group"})
    return fields, mask


class Session:
    def __init__(self, api, state, server, db, phase, cases):
        self.api, self.state, self.server, self.db = api, state, server, db
        self.phase, self.cases, self.frames, self.updates = phase, cases, [], []
        self.identity = {key: server.evidence[key] for key in ("pid", "binary", "sha256", "config")}
        self.identity.update(client_sha256=fx.CLIENT_SHA256, queries={})

    def batch(self, requests):
        actual = cc.substitute(requests, self.state.ids)
        payload = {**self.identity, "batch": [{"request": req} for req in actual]}
        calls = self.server.run(HERE / "repo_trash_probe.py", payload)
        for symbolic, req, call in zip(requests, actual, calls, strict=True):
            require(call["request"] == self.api.digest(req), f"{req[0]} 实际请求不符")
            decoded = rpc.expected_decoded(req[0], json.loads(call["text"]))
            require(self.api.canonical(decoded) == self.api.canonical(call["typed"]), f"{req[0]} 原客户端解码不符")
            self.frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                                self.api.digest(call["typed"])])
            call["request"] = symbolic
        return calls

    def record(self, name, call, expected, mask=()):
        first.record(self.api, self.cases, self.phase + "-" + name, call, expected, mask)
        self.cases[-1].update(phase=self.phase, frozen=False)

    def inspect(self, label, aliases, previous=None):
        state = self.state
        checks = []

        def add(name, req, ret=None, alias=None):
            expected, mask = repo_fields(state, alias, req[0]) if alias else ({"ret": ret}, ())
            checks.append((label + "-" + name, req, expected, mask))

        add("origin", [GET, "$origin"], alias="origin")
        add("payload", [first.LOOKUP, "$origin", state.paths["doc"] + "/payload.txt"], fx.FILE)
        add("view-payload", [first.LOOKUP, "$doc", "/payload.txt"], fx.FILE)
        for key in aliases:
            view = "$" + key
            active = key in state.paths
            name = key if active else None
            path = state.paths.get(key) or previous[key]
            add(key, [GET, view], alias=name)
            add(key + "-reader", ["check_permission", view, share.READER], "r" if active else None)
            add(key + "-member", ["check_permission", view, MEMBER], "rw" if active else None)
            for kind, recipient in ((PERSONAL, share.READER), (GROUP, 2)):
                add(key + "-" + kind, [kind, "$origin", path, recipient, 0], alias=name)
                if previous and active and previous.get(key, path) != path:
                    add(key + "-old-" + kind, [kind, "$origin", previous[key], recipient, 0])
        add("drained", POP)
        calls = self.batch([entry[1] for entry in checks])
        for (name, _, expected, mask), call in zip(checks, calls, strict=True):
            self.record(name, call, expected, mask)
        require(fx.poll(self.server, self.db) == state.rows, f"{label} 回读后业务行不符")

    def write(self, label, method, old, new):
        state = self.state
        previous, before = state.paths.copy(), deepcopy(state.rows)
        write, = self.batch([request(method, old, new)])
        self.record(label, write, {"ret": {"background": False, "task-id": None} if method == MOVE else 0})
        # 探针退出后独立取一致快照，避免 SQLite 读事务阻塞后台写入。写请求始终只发一次。
        immediate = rows = fx.poll(self.server, self.db)
        head = target(rows, "Branch", state.origin)[3]
        stamp = sql.in_window(target(rows, "RepoInfo", state.origin)[3], write["window"])
        require(head != state.commits["origin"]["commit_id"], f"{label} 来源 master 未更新")
        changed = [k for k, p in previous.items() if p == old or p.startswith(old + "/")]
        deadline = time.monotonic() + 30
        # 无关路径没有可以等待的写入，跨过原版 1 秒调度周期再复查。
        if not changed:
            time.sleep(1.2)
            rows = fx.poll(self.server, self.db)
        while not ready(rows, state, old, new, method, head):
            require(time.monotonic() < deadline, f"{label} 路径、库名、删除标记或统计未收敛")
            time.sleep(0.1)
            rows = fx.poll(self.server, self.db)
        event, listing = self.batch([POP, [first.LIST, "$origin", head, "/"]])
        view_stamp = None
        if new and old in previous.values():
            rid = state.ids[changed[0]]
            view_stamp = sql.in_window(target(rows, "RepoInfo", rid)[3], (stamp, event["window"][0]))
        times = {d["obj-name"]: d["mtime"] for d in json.loads(listing["text"])["ret"]}
        if method in (DELETE, MOVE):
            for p in (old, new) if new else (old,):
                sql.in_window(times[PurePosixPath(p).parent.name], (write["window"][0], stamp))
        require(state.apply(method, old, new, times, stamp, view_stamp) == head, f"{label} 来源提交或目录 ID 不符")
        complete = model.transition(before, state.rows, immediate, state.origin)
        while not model.transition(before, state.rows, rows, state.origin):
            require(time.monotonic() < deadline, f"{label} 业务行未收敛")
            time.sleep(0.1)
            rows = fx.poll(self.server, self.db)
        notice = json.loads(event["text"])["ret"]
        require(isinstance(notice, dict) and set(notice) == {"content", "ctime"}, f"{label} 更新事件缺失")
        event_time = sql.in_window(notice["ctime"], (stamp, write["window"][1]))
        msg = json.dumps({"msg_type": "repo-update", "repo_id": state.origin, "commit_id": head})
        self.record(label + "-event", event, {"content": msg, "ctime": event_time}, ("content", "ctime"))
        top = [first.dirent(state.tree[p]) for p in sorted(state.tree, reverse=True) if len(p.parts) == 2]
        self.record(label + "-root", listing, top, ("obj-id", "mtime"))
        self.updates.append({"name": label, "method": method, "old": old, "new": new, "head": head,
                             "parent": state.commits["origin"]["parent_id"], "root": state.commits["origin"]["root_id"],
                             "removed": {a: state.ids[a] for a in model.PATHS if a not in state.paths},
                             "settled_at": event["window"][0],
                             "window": write["window"], "ctime": stamp, "event_ctime": event_time,
                             "immediate": complete, "immediate_sha256": self.api.digest(immediate),
                             "rows_sha256": self.api.digest(rows), "views": state.views(),
                             "size_head": target(rows, "RepoSize", state.origin)[3]})
        self.inspect(label, changed or state.paths, previous)

    def run(self):
        require(fx.poll(self.server, self.db) == self.state.rows, f"{self.phase} 启动后业务行发生变化")
        if self.phase == "steps":
            self.inspect("initial", model.PATHS)
            for change in CHANGES:
                self.write(*change)
        else:
            self.inspect("read", model.PATHS, {"deep": "/shelf/sibling/deeper", "empty": "/team/renamed"})
            if self.phase == "after_c_handoff":
                self.write(*HANDOFF)


def run_copy(api, seed, programs, factory):
    with TemporaryDirectory(prefix="virtual-paths-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            db.restore(seed.snapshot)
            report["mysql_uuid"] = check_mysql(api, db, seed.info)
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "复用造数 MySQL")
        state = model.State(seed)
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
                session = Session(api, state, server, db, phase, report["cases"])
                session.run()
                server.stop_and_export(after)
            report["phases"][phase] = {**state.export(api, after, db, seed.other), "updates": session.updates,
                                       "frames_sha256": api.digest(session.frames)}
            current = after
        return report


def compare(api, backend, seed, copies):
    for copy in copies:
        phases = copy["phases"]
        require(tuple(phases) == PHASES and len(copy["processes"]) == 4, "路径变更阶段或进程不完整")
        for before, after in (PHASES[:2], PHASES[2:]):
            require(all(phases[before][k] == phases[after][k] for k in phases[before]
                        if k not in ("frames_sha256", "updates")), "重启后映射、统计或对象发生变化")
        require([u["name"] for u in phases["steps"]["updates"]] == [c[0] for c in CHANGES]
                and phases["after_c_handoff"]["parent"] == phases["steps"]["head"]
                and phases["verify"]["views"]["doc"]["path"] == HANDOFF[3], "步骤或接管续写不完整")
    return cc.compare(api, copies, {"backend": backend, "container": seed.info["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    require(replay.file_sha256(fx.SAMPLE) == fx.PAYLOAD, "冻结载荷摘要不符")
    programs = {}
    with TemporaryDirectory(prefix="virtual-paths-source-") as tmp:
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
                "writes": sum(c["method"] in (RENAME, DELETE, MOVE) for c in cases),
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
