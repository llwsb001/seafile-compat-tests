"""同端两份 C 对照库编辑、所有者转移与重启接管，随后才允许独立候选运行。"""

import hashlib
import json
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "library_metadata_rows.py")))
rpc = SimpleNamespace(**runpy.run_path(str(HERE / "read_rpc_matrix.py")))
fx, sql, require, target = model.fx, model.sql, model.require, model.target
first, share, cc, PHASES = fx.first, fx.share, fx.cc, fx.PHASES
EDIT, SET = "seafile_edit_repo", "seafile_set_repo_owner"
GET, OWNER = "seafile_get_repo", "seafile_get_repo_owner"
LIST, PERM = "seafile_list_owned_repos", "check_permission"
POP = ["pop_event", "seaf_server.event"]
ORPHAN = "8c8db9f5-a99a-46ef-b18a-917249dbaccb"
MISSING = "b95bb53f-fe08-469f-b060-50cc4ca4bbd1"
NEW = "NewOwner@Example.Test"
DETACHED = "detached@example.test"
AUX = "surface-other@example.test"
V6 = ("7659a25c7350f4556367ba30b8543aee1a77a85e42a7e35a0811a526ba8b5115",
      "0ef85d2ae8103373902322a679f630409048e55c72271a708b59e08904ac597b")
REPO_MASK = ("last-modify", "last-modified", "head-cmmt-id", "root")


def plan_for(backend):
    plan = fx.profiles(backend)[fx.LIBRARY]
    # 保留 v8 的目录、已有文件、两级授权和实际引用，跳过其后的删库。
    plan["c_setup"] = plan["c_setup"][:5]
    plan["seed"].append({"sql": "DELETE FROM RepoOwner WHERE repo_id=?", "params": [ORPHAN]})
    profile = "collaborator-moves-into-another-owners-library"
    v6 = cc.frozen("v6/shared-library-move.json", V6[0])["profiles"][profile]
    answer = cc.frozen("v6/shared-library-move.expected.json", V6[1])[profile]["c_setup"][0]
    step = cc.substitute(v6["c_setup"][0], v6["symbols"])
    require(step["name"] == answer["name"] == "set-target-owner"
            and step["request"] == [SET, "other@example.test", plan["symbols"]["other"]]
            and answer["raw"] == error("Invalid repo id") and answer["python"] == {"error": "Invalid repo id"},
            "v6 所有者参数次序或错误样本不符")
    plan["v6"] = step["request"]
    return plan


def error(message):
    return {"ret": -1, "err_code": 503, "err_msg": message}


def event(update, call):
    value = json.loads(call["text"])["ret"]
    require(isinstance(value, dict) and set(value) == {"content", "ctime"}, "缺少库更新事件")
    stamp = sql.in_window(value["ctime"], update["window"])
    require(update["ctime"] <= stamp <= call["window"][0], "事件早于提交或晚于消费")
    update["event_ctime"] = stamp
    message = {"msg_type": "repo-update", "repo_id": update["repo"], "commit_id": update["head"]}
    return {"content": json.dumps(message), "ctime": stamp}


def repo_fields(obj):
    rid = obj["repo_id"]
    has_file = obj["root_id"] != fx.v1.ZERO
    return {"id": rid, "repo-id": rid, "store-id": rid, "is-virtual": False, "name": obj["repo_name"],
            "repo-name": obj["repo_name"], "desc": obj["repo_desc"], "repo-desc": obj["repo_desc"],
            "last-modifier": obj["creator_name"].lower(), "last-modify": obj["ctime"],
            "last-modified": obj["ctime"], "head-cmmt-id": obj["commit_id"], "root": obj["root_id"],
            "file-count": int(has_file), "size": 69 if has_file else 0}


def commit_fields(obj):
    return {"id": obj["commit_id"], "repo-id": obj["repo_id"], "root-id": obj["root_id"],
            "parent-id": obj["parent_id"], "second-parent-id": None, "ctime": obj["ctime"],
            "creator": fx.v1.ZERO, "creator-name": obj["creator_name"].lower(), "desc": obj["description"]}


class Session:
    def __init__(self, api, server, db, phase, state, cases):
        self.api, self.server, self.db, self.phase = api, server, db, phase
        self.state, self.cases, self.frames = state, cases, []
        self.origin, self.other = state.origin, state.other
        self.view = state.symbols["view"]
        self.payload = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
        self.payload.update(client_sha256=fx.CLIENT_SHA256, queries={} if db else first.sqlite_queries())
        state.check_rows(api, fx.poll(server, db), phase + "-start")

    def batch(self, requests, *, collision=False, separate=False):
        script = HERE / "repo_trash_probe.py"
        if collision:
            self.api.docker("cp", script, f"{self.server.container_id}:/tmp/repo_trash_probe.py")
            script = HERE / "library_metadata_probe.py"
        batch = [{"request": req} for req in requests]
        if separate:
            batch[0]["wait_seconds"] = 1.05
        calls = self.server.run(script, {**self.payload, "batch": batch})
        for req, call in zip(requests, calls, strict=True):
            require(call["request"] == self.api.digest(req), f"{req[0]} 实际请求不符")
            decoded = rpc.expected_decoded(req[0], json.loads(call["text"]))
            require(self.api.canonical(call["typed"]) == self.api.canonical(decoded), f"{req[0]} 原客户端解码不符")
            self.frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                                self.api.digest(call["typed"])])
            # 只有造数产生的虚拟库 UUID 会出现在这些标量请求中。
            call["request"] = ["$view" if part == self.view else part for part in req]
        if self.db:
            calls[-1]["rows"] = first.mysql_rows(self.db)
        return calls

    def record(self, name, call, expected, mask=()):
        label = self.phase + "-" + name
        first.record(self.api, self.cases, label, call, expected, mask)
        case = self.cases[-1]
        case["phase"] = self.phase
        if call["rows"] is not None:
            case["rows"] = self.state.check_rows(self.api, call["rows"], label)

    def checks(self, *checks):
        calls = self.batch([entry[1] for entry in checks])
        for (name, _, value), call in zip(checks, calls, strict=True):
            self.record(name, call, value if isinstance(value, dict) else {"ret": value})

    def transfer(self, name, repo, owner):
        request = [SET, repo, owner]
        write, empty = self.batch([request, POP])
        model.transfer(self.state.rows, self.state.counters, repo, owner)
        self.record(name, write, {"ret": 0})
        self.record(name + "-no-event", empty, {"ret": None})

    def owned(self, name, owner, repo):
        call, = self.batch([[LIST, owner, 0, -1, -1]])
        if repo is None:
            self.record(name, call, {"ret": None})
            return
        rows = self.state.rows
        _, _, title, stamp, _, _, author, *_ = target(rows, "RepoInfo", repo)
        expected = {"id": repo, "repo-id": repo, "name": title, "repo-name": title, "root": "",
                    "desc": None, "repo-desc": None, "last-modify": stamp, "last-modified": stamp,
                    "last-modifier": author, "head-cmmt-id": target(rows, "Branch", repo)[3],
                    "size": 69 if repo == self.origin else 0}
        self.record(name, call, [expected], REPO_MASK)

    def commit(self, label, repo):
        obj = self.state.commits[repo]
        call, = self.batch([[first.COMMIT, repo, 1, obj["commit_id"]]])
        self.record(label + "-commit", call, commit_fields(obj), ("id", "root-id", "parent-id", "ctime"))

    def publish(self, label, request, write, read, *, collision=False):
        stamp = json.loads(read["text"])["ret"]["last-modify"]
        update = self.state.publish(label, request, write["window"], stamp, collision=collision)
        self.record(label, write, {"ret": 0})
        self.record(label + "-repo", read, repo_fields(self.state.commits[request[1]]), REPO_MASK)
        return update

    def edit(self, label, name, desc, user, *, separate=False):
        request = [EDIT, self.origin, name, desc, user]
        write, read, notice, empty = self.batch([request, [GET, self.origin], POP, POP], separate=separate)
        update = self.publish(label, request, write, read)
        self.record(label + "-event", notice, event(update, notice), ("content", "ctime"))
        self.record(label + "-drained", empty, {"ret": None})
        self.commit(label, self.origin)

    def collide(self):
        # 同一连接，同一仓库、作者、根和秒值。两次均读取库并消费事件。
        repo = self.other
        a = [EDIT, repo, "collision-first", "first description", AUX]
        b = [EDIT, repo, "collision-second", "second description", AUX]
        w1, r1, w2, r2 = self.batch([a, [GET, repo], b, [GET, repo]], collision=True)
        one = self.publish("collision-first", a, w1, r1)
        two = self.publish("collision-second", b, w2, r2, collision=True)
        n1, n2, empty = self.batch([POP, POP, POP])
        for update, notice in ((one, n1), (two, n2)):
            self.record(update["name"] + "-event", notice, event(update, notice), ("content", "ctime"))
        self.record("collision-drained", empty, {"ret": None})
        self.commit("collision", repo)

    def steps(self, reversed_arguments):
        repo, owner, reader, docs = self.origin, share.OWNER, share.READER, share.DOCS
        null = error("Argument should not be null")
        invalid = error("Invalid repo id")
        fields = error("At least one argument should be non-null")
        self.checks(
            ("starts-empty", POP, None),
            ("set-target-owner", reversed_arguments, invalid),
            ("null-repo", [SET, None, AUX], null),
            ("null-owner", [SET, repo, None], null),
            ("null-priority", [SET, "invalid", None], null),
            ("invalid-owner-repo", [SET, "bad", AUX], invalid),
            ("no-edit", [EDIT, repo, None, None, owner], fields),
            ("no-edit-before-invalid-id", [EDIT, "bad", None, None, None], fields),
            ("edit-null-id", [EDIT, None, "name", None, None], invalid),
            ("edit-invalid-id", [EDIT, "bad", None, "description", owner], invalid),
            ("edit-missing-id", [EDIT, MISSING, "name", None, owner], error("No such library")),
            ("reject-owner", [SET, repo, model.REJECT], -1),
            ("failures-no-event", POP, None),
            ("owner-intact", [OWNER, repo], owner),
            ("share-intact", [PERM, repo, reader], "r"),
            ("view-intact", [PERM, self.view, reader], "r"),
        )
        self.transfer("same-owner", repo, owner)
        self.checks(("same-still-shared", [PERM, repo, reader], "r"),
                    ("same-still-virtual", [PERM, self.view, reader], "r"))
        self.transfer("missing-library", MISSING, AUX)
        self.checks(("missing-owner-row", [OWNER, MISSING], AUX), ("still-missing", [GET, MISSING], None),
                    ("orphan", [OWNER, ORPHAN], None), ("orphan-share-hidden", [PERM, ORPHAN, reader], None))
        mixed = "Adopted@Example.Test"
        self.transfer("adopt", ORPHAN, mixed)
        self.transfer("normalized-owner", ORPHAN, mixed.lower())
        self.checks(("adopted", [OWNER, ORPHAN], mixed.lower()), ("retained-share", [PERM, ORPHAN, reader], "r"))
        self.owned("mixed-list", mixed, ORPHAN)
        self.owned("lower-list", mixed.lower(), ORPHAN if self.db else None)
        self.transfer("case-only", ORPHAN, mixed)
        self.checks(("case-revokes", [PERM, ORPHAN, reader], None),
                    ("docs-before", [PERM, docs, reader], "r"))
        self.transfer("direct-view", docs, DETACHED)
        self.checks(("detached-owner", [OWNER, docs], DETACHED),
                    ("detached-reader", [PERM, docs, reader], None),
                    ("detached-writer", [PERM, docs, DETACHED], "rw"))
        self.detached("direct")
        self.transfer("surface-transfer", self.other, AUX)
        self.checks(("surface-owner", [OWNER, self.other], AUX),
                    ("surface-revoked", [PERM, self.other, reader], None))
        self.edit("surface-edit", "SQLite Surface Renamed", "updated", owner)
        self.edit("rename", '新库名 "一"', None, "Editor@Example.Test")
        self.edit("describe", None, "第二行\n测试", None)
        self.edit("unchanged", '新库名 "一"', "第二行\n测试", None, separate=True)
        self.edit("empty-values", "", "", reader)
        self.transfer("transfer-origin", repo, NEW)
        self.checks(("old-owner", [PERM, repo, owner], None), ("new-case", [PERM, repo, NEW], None),
                    ("virtual-owner-cleared", [OWNER, self.view], None), ("virtual-gone", [GET, self.view], None))
        self.owned("new-owner-list", NEW, repo)
        self.edit("rejected-summary", model.STALE, "description committed", "Fresh@Example.Test")
        self.owned("stale-list", NEW, repo)
        self.edit("refresh-summary", "候选资料库", None, None)
        self.owned("fresh-list", NEW, repo)
        self.collide()

    def detached(self, label):
        call, = self.batch([[GET, share.DOCS]])
        self.record(label + "-detached", call, {"id": share.DOCS, "is-virtual": False, "origin-repo-id": None,
                                                "store-id": share.DOCS}, ("id",))

    def readback(self, label, owner):
        repo = self.origin
        self.checks(
            (label + "-owner", [OWNER, repo], owner),
            (label + "-active", [PERM, repo, owner], "rw"),
            (label + "-revoked", [PERM, repo, share.READER], None),
            (label + "-virtual", [PERM, self.view, share.READER], None),
            (label + "-payload", [first.LOOKUP, repo, "/trash-check/payload.txt"], fx.FILE),
            (label + "-empty", POP, None),
        )
        self.detached(label)
        for role, rid in (("origin", repo), ("collision", self.other)):
            call, = self.batch([[GET, rid]])
            self.record(label + "-" + role, call, repo_fields(self.state.commits[rid]), REPO_MASK)
            self.commit(label + "-" + role, rid)
        self.owned(label + "-list", NEW, None if owner == share.OWNER else repo)


def check_db(api, db, source):
    if db is not None:
        require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == source["mysql_image"],
                "MySQL 镜像与原版造数不符")


def run_copy(api, seed, plan, source, programs, factory):
    with TemporaryDirectory(prefix="metadata-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            check_db(api, db, source)
            db.restore(seed.snapshot)
            report["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "复用造数 MySQL")
        state = model.State(api, seed, plan["symbols"])
        initial = (seed.rows, seed.other, seed.counters)
        require(sql.stopped(api, current, db) == initial and share.data.storage(api, current) == seed.info["storage"],
                "初始业务表、模式、主键或对象不符")
        report["input_sha256"] = api.digest([*initial, seed.info["storage"]])
        model.faults(current, db)
        before, schema, keys = sql.stopped(api, current, db)
        require(before == seed.rows and keys == seed.counters and schema != seed.other, "拒写条件安装不符")
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            count = len(state.updates)
            with make(current, db, config_append="") as server:
                report["processes"].append(fx.identify(api, server, db, programs, original))
                session = Session(api, server, db, phase, state, report["cases"])
                if phase == "steps":
                    session.steps(plan["v6"])
                else:
                    session.readback("read", share.OWNER if phase == "verify" else NEW.lower())
                    if phase == "after_c_handoff":
                        session.transfer("restore-owner", state.origin, share.OWNER)
                        session.edit("c-continues", "C 接管后续写", None, share.OWNER)
                        session.readback("written", share.OWNER)
                server.stop_and_export(after)
            evidence = state.export(api, after, db, schema, session.frames)
            evidence["updates"] = state.updates[count:]
            report["phases"][phase] = evidence
            if phase == "steps":
                model.faults(after, db, remove=True)
                schema = seed.other
                require(sql.stopped(api, after, db) == (state.rows, schema, state.counters), "卸载触发器后数据或模式不符")
            current = after
        return report


def compare(api, backend, seed, copies):
    order = [phase for phase, count in zip(PHASES, (100, 12, 31, 12), strict=True) for _ in range(count)]
    for copy in copies:
        phases = copy["phases"]
        require(tuple(phases) == PHASES and len(copy["processes"]) == len(PHASES)
                and [c["phase"] for c in copy["cases"]] == order, "缺少请求、阶段或独立进程")
        edits = [case for case in copy["cases"] if case["method"] == EDIT and case["error"] is None]
        updates = [update for phase in phases.values() for update in phase["updates"]]
        require(len(updates) == len(edits) == 10 and sum(u["collision"] for u in updates) == 1
                and sum(not u["summary_updated"] for u in updates) == 1
                and all("event_ctime" in u for u in updates), "缺少正常编辑、碰撞、摘要拒写或事件")
        steps, restart, handoff, verify = phases.values()
        require(steps["storage"] == restart["storage"] and handoff["storage"] == verify["storage"]
                and restart["head"] == handoff["parent"] and verify["head"] != steps["head"]
                and all(p["root"] == seed.history.commits[-1]["root_id"] and p["size_head"] == seed.history.head
                        for p in phases.values()), "重启、接管、父链或原统计头不符")
    return cc.compare(api, copies, {"backend": backend, "container": seed.info["processes"][0]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    require(replay.file_sha256(fx.SAMPLE) == fx.PAYLOAD, "v6 文件摘要不符")
    plan, programs = plan_for(backend), {}
    with TemporaryDirectory(prefix="metadata-seed-") as tmp:
        root = Path(tmp)
        base = root / "v2"
        base.mkdir()
        if backend == "mysql" and sql_dir is None:
            sql_dir = fx.mysql_scripts(replay, root)
        snapshot, source = share.data.prepare(replay, backend, base, "granted", sql_dir)
        source.update(storage=share.data.storage(replay, base), payload_sha256=fx.PAYLOAD,
                      v2_manifest=share.data.MANIFEST, v6=V6, v8=fx.SUITES["repo-trash"])
        with cc.sandbox(replay, snapshot) as db:
            check_db(replay, db, source)
            seed = fx.prepare(replay, base, snapshot, db, plan, programs, root / "seed")
            seed.info.update(head=seed.history.head, root=seed.history.commits[-1]["root_id"],
                             counters_sha256=replay.digest(seed.counters))
        copies = [run_copy(replay, seed, plan, source, programs, None) for _ in range(2)]
        digest = compare(replay, backend, seed, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, plan, source, programs, candidate))
            compare(replay, backend, seed, copies)
        cases = copies[0]["cases"]
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": source, "setup": seed.info, "cases": cases, "calls": len(cases),
                "writes": sum(c["method"] in (EDIT, SET) for c in cases), "sha256": digest,
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
