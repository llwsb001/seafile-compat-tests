"""冻结 v5 六个加密库和一个普通库。先由同后端两份原版自比，再验证候选与原版接管。"""

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_transfer_objects.py")))
cross = SimpleNamespace(**runpy.run_path(str(HERE / "cross_transfer_fixture.py")))
files, p, fx, require = model.files, model.p, model.fx, model.require
keys, cc, PHASES, share = files.keys, files.cc, files.PHASES, files.share
PLAIN, INTERNAL = model.PLAIN, cross.INTERNAL
LENGTHS = (244, 67, 135, 70)
SIZES = {
    "v1": (0, 15, 16, 17, 33), "v2": (0, 15, 16, 17, 33, p.LARGE),
    "v3": (15, 16, 33, p.LARGE), "v4": (15, 16, 33, p.LARGE),
    "v2-pbkdf2": (15, 16), "v4-argon2id": (15, 16),
}


@dataclass(frozen=True)
class Transfer(cross.Transfer):
    source: str = ""
    destination: str = ""
    user: str = "$owner"

    @property
    def src(self):
        return self.source

    @property
    def dst(self):
        return self.destination

    def item(self):
        item = super().item()
        item["request"][-3] = self.user
        return item


def tx(label, src, dst, old, name, *, background=False, progress=None, **options):
    if progress is None:
        progress = (0, 0) if "reason" in options else (1, 1)
    return Transfer(label, (old,), (name,), source=src, destination=dst,
                    mode="tracked" if background else "sync", progress=progress, **options)


COLD = (
    tx("locked-destination", PLAIN, "v1", "small.bin", "cold", reason="Failed to copy"),
    tx("locked-source", "v1", PLAIN, "seed.bin", "cold", move=True, reason="Failed to move"),
    tx("locked-both", "v1", "v2", "seed.bin", "cold", background=True, reason=INTERNAL),
)
PARTIAL = (
    tx("locked-before-name", "v1", "v2", "", "cold", move=True, background=True, reason=INTERNAL),
    tx("source-only", "v1", "v2", "seed.bin", "cold", reason="Failed to copy"),
)
OTHER = (
    tx("destination-only", "v1", "v2", "seed.bin", "cold", user="$other", background=True, reason=INTERNAL),
    tx("other-user", PLAIN, "v1", "small.bin", "cold", user="$other", move=True, reason="Failed to move"),
)


def transfers():
    yield tx("unlocked-empty-name", "v1", "v2", "", "cold", move=True, background=True, reason="Invalid arguments")
    yield tx("other-unlocked", "v1", "v2", "seed.bin", "other.bin", user="$other", background=True)
    yield tx("missing-folder", "v1", "v4", "seed.bin", "absent.bin", path="/missing", move=True,
             background=True, progress=(1, 1), reason=INTERNAL)
    yield Transfer("cancel-encrypted-move", ("seed.bin", "sealed.txt"), ("discard", "unused"),
                   source="v1", destination="v3", move=True, mode="tracked", reason="canceled", progress=(1, 2))
    # 相邻库交替使用不同长度，重加密必须生成新块，不能只命中首次导入的对象。
    for i, alias in enumerate(p.ALIASES):
        source = "small.bin" if i % 2 == 0 else "extra.bin"
        yield tx("encrypt-" + alias, PLAIN, alias, source, "encrypted.bin")
    for i, alias in enumerate(p.ALIASES):
        dst = p.ALIASES[(i + 1) % len(p.ALIASES)]
        yield tx("rewrap-" + alias, alias, dst, "encrypted.bin", "rewrapped.bin", move=True, background=True)
        yield tx("decrypt-" + dst, dst, PLAIN, "rewrapped.bin", dst + ".bin")
    yield tx("encrypt-tree", PLAIN, "v2", "tree", "folder", background=True, progress=(2, 2))
    yield tx("rewrap-tree", "v2", "v1", "folder", "incoming", move=True)
    yield tx("decrypt-tree", "v1", PLAIN, "incoming", "roundtrip", background=True, progress=(2, 2))
    yield tx("encrypt-wide", PLAIN, "v4", "wide.bin", "large.bin", move=True)
    yield tx("rewrap-wide", "v4", "v3", "large.bin", "multi.bin", background=True)
    yield tx("decrypt-wide", "v3", PLAIN, "multi.bin", "returned.bin", move=True, background=True)


HOT = tuple(transfers())
WRITES = {
    "steps": COLD + PARTIAL + OTHER + HOT,
    "after_restart": (),
    "after_c_handoff": (
        tx("C-rewrap", "v4", "v2", "large.bin", "copied.bin"),
        tx("C-decrypt", "v2", PLAIN, "other.bin", "from-C.bin", move=True),
        tx("C-encrypt", PLAIN, "v1", "extra.bin", "new.bin", move=True),
    ),
    "verify": (),
}


class Session(cross.Session):
    def __init__(self, api, server, db, state, phase, cases, specs):
        super().__init__(api, server, db, state, phase, cases)
        self.helper = files.Session(api, server, db, phase, state, specs, cases)
        self.frames = self.helper.frames
        api.docker("cp", files.PROBE, f"{server.container_id}:/tmp/encrypted_files_probe.py")

    def guard(self, tx):
        entry = self.state.entries[tx.src][tx.sources[1]]
        return model.path("fs", self.state.symbols[tx.src], entry["id"])

    def delta(self):
        return self.server.run(HERE / "encrypted_transfer_probe.py", self.state.objects)

    def links(self, tx, added):
        # 已逐块检查目标存储归属、摘要和重算后的文件 ID，跨加密边界不能沿用源块。
        return []

    def inspect(self, aliases, *, unlock):
        batch, steps = [], []
        for alias in aliases:
            rid = "$" + alias
            prefix = ("open-" if unlock else "close-") + alias
            if unlock:
                steps += [(prefix + "-cold", ["seafile_is_passwd_set", rid, "$owner"], {"ret": 0}),
                          (prefix + "-unlock", [p.SET, rid, "$owner", "$password"], {"ret": 0})]
            steps.append((prefix + "-decrypt", [p.GET, rid, "$owner"], None))
        for _, req, _ in steps:
            item = {"request": cc.substitute(req, self.state.symbols)}
            if req[0] == p.GET:
                alias = req[1][1:]
                spec = self.helper.specs[alias]
                require(item["request"] == spec["request"], "解锁用户或库与冻结数据不符")
                item.update(decrypt=spec["decrypt"], expected=spec["expected"], sizes=SIZES[alias],
                            readback=[f["size"] for f in self.state.indexed[alias]])
            batch.append(item)
        actual, _ = self.helper.probe(batch)
        for (name, req, expected), item, call in zip(steps, batch, actual["calls"], strict=True):
            if req[0] == p.GET:
                self.state.register(req[1][1:], item["sizes"], call["files"])
                expected = item["expected"]["raw"]
            self.helper.check(name, req, call, expected)

    def seed(self):
        self.inspect(p.ALIASES, unlock=True)
        for spec in model.SEED:
            alias, parent, name, size = spec
            label = "seed-" + name
            if size is None:
                req = ["seafile_post_dir", "$" + alias, parent, name, "$owner"]
            else:
                req = [p.POST, "$" + alias, p.SOURCE + "0", parent, name, "$owner"]
            payload = [{"request": cc.substitute(req, self.state.symbols)}]
            result, rows = self.helper.probe(payload, SimpleNamespace(sizes=() if size is None else (size,)))
            call, = result["calls"]
            self.helper.check(label, req, call, {"ret": 0})
            self.cases[-1].update(sources_sha256=self.api.digest(result["sources"]))
            before = deepcopy(self.state.rows)
            commit = self.state.seed(spec, result["added"], rows, call["window"])
            fx.settled(self.server, self.db, before, self.state.rows, rows, name)
            event, drained = self.helper.probe([{"request": p.POP}] * 2)[0]["calls"]
            self.helper.check(label + "-event", p.POP, event, files.event(commit, call["window"], event),
                              {"ret": {"content": "$update", "ctime": "$time"}})
            self.helper.check(label + "-drained", p.POP, drained, {"ret": None})
            self.writes.append(commit)
        self.inspect(("v1",), unlock=False)

    def readback(self, prefix):
        steps = [(prefix + "-no-event", p.POP, {"ret": None})]
        for alias in model.ALIASES:
            rid = "$" + alias
            steps.append((prefix + "-size-" + alias, ["seafile_server_repo_size", rid],
                          {"ret": self.state.views[alias]["size"]}))
            expected = {name: e["id"] for name, e in model.leaves(self.state.entries[alias], self.state.trees)}
            expected.update({name: None for name in self.state.deleted[alias]})
            for name, oid in sorted(expected.items()):
                steps.append((prefix + "-" + alias + name, [p.LOOKUP, rid, name], {"ret": oid}))
        self.helper.reads(steps)

    def execute(self):
        self.helper.reads([("initial-no-event", p.POP, {"ret": None})])
        if self.phase == "c_setup":
            self.seed()
        elif self.phase == "steps":
            for change in COLD:
                self.transfer(change)
            self.inspect(("v1",), unlock=True)
            for change in PARTIAL:
                self.transfer(change)
            self.inspect(p.ALIASES[1:], unlock=True)
            self.helper.reads([("other-target", [p.SET, "$v2", "$other", "$password"], {"ret": 0})])
            for change in OTHER:
                self.transfer(change)
            self.helper.reads([("other-source", [p.SET, "$v1", "$other", "$password"], {"ret": 0})])
            for change in HOT:
                self.transfer(change)
        else:
            self.inspect(p.ALIASES, unlock=True)
            if self.phase == "after_c_handoff":
                self.readback("C-opens")
            for change in WRITES[self.phase]:
                self.transfer(change)
        if self.phase != "c_setup":
            if self.writes:
                self.inspect(p.ALIASES, unlock=False)
            self.readback("final")
        return {"before": self.before, "writes": self.writes, "frames_sha256": self.api.digest(self.frames)}


def prepare(api, backend, tmp, programs, sql_dir):
    profile = keys.plan(api)
    initial, snapshot, info = keys.restore(api, tmp, backend, sql_dir)
    root = tmp / "seed"
    root.mkdir()
    specs = {a: next(s for s in profile.steps["steps"] if s["name"] == a + "-key") for a in p.ALIASES}
    with cc.sandbox(api, snapshot) as db:
        if db:
            info["mysql_uuid"] = keys.mysql_start(api, db, snapshot, info)
        state = model.State(api, initial, db, profile.symbols)
        info["cases"] = []
        with api.CServer(initial, db) as server:
            info["process"] = fx.identify(api, server, db, programs, True)
            info.update(Session(api, server, db, state, "c_setup", info["cases"], specs).execute())
            server.stop_and_export(root)
        info.update(state.export(api, root, db))
        info["database_sha256"] = api.digest([state.rows, state.other, state.counters])
        return SimpleNamespace(root=root, snapshot=db.snapshot() if db else None, info=info, state=state, specs=specs)


def run_copy(api, seed, programs, factory):
    with TemporaryDirectory(prefix="encrypted-transfer-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            report["mysql_uuid"] = keys.mysql_start(api, db, seed.snapshot, seed.info)
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "造数与回放复用了数据库实例")
        state = deepcopy(seed.state)
        initial = state.export(api, current, db)
        report["input_sha256"] = api.digest([api.digest([state.rows, state.other, state.counters]), initial["storage"]])
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db) as server:
                report["processes"].append(fx.identify(api, server, db, programs, original))
                row = Session(api, server, db, state, phase, report["cases"], seed.specs).execute()
                server.stop_and_export(after)
            report["phases"][phase] = {**row, **state.export(api, after, db)}
            current = after
        report["actual_calls"] = len(report["cases"]) + sum(
            len(w["polls"]) for phase in report["phases"].values() for w in phase["writes"])
        return report


def compare(api, backend, seed, copies):
    source = seed.info
    order = [phase for phase, n in zip(PHASES, LENGTHS, strict=True) for _ in range(n)]
    require(len(source["cases"]) == 41, "原版造数步骤缺失")
    for copy in copies:
        phases = copy["phases"]
        require([case["phase"] for case in copy["cases"]] == order, "四阶段固定调用不完整")
        require(tuple(phases) == PHASES and len(copy["processes"]) == len(PHASES)
                and copy["input_sha256"] == api.digest([source["database_sha256"], source["storage"]]),
                "起始快照、进程或交接阶段不符")
        before = source["views"]
        for phase, row in phases.items():
            require(row["before"] == before, "重启或接管未沿用上次停服状态")
            for change, write in zip(WRITES[phase], row["writes"], strict=True):
                expected = change.status()["raw"]["ret"] if change.task else None
                require(write["name"] == change.name and write["task"] == expected
                        and write["lease_break"] == (change.reason == "canceled")
                        and tuple(c["alias"] for c in write["commits"]) == change.changed,
                        f"{change.name} 进度、取消时序或提交顺序不符")
            require(row["files"] == copies[0]["phases"][phase]["files"], "副本间文件或块的摘要及顺序不符")
            before = row["views"]
        for first, second in (PHASES[:2], PHASES[2:]):
            require(all(phases[first][k] == phases[second][k] for k in
                        ("storage", "views", "files", "rows_sha256", "other_sha256", "counters_sha256")),
                    "重启后对象、业务行或主键改变")
    return cc.compare(api, copies, {"backend": backend, "container": source["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    programs = {}
    with TemporaryDirectory(prefix="encrypted-transfer-source-") as tmp:
        seed = prepare(replay, backend, Path(tmp), programs, sql_dir)
        copies = [run_copy(replay, seed, programs, None) for _ in range(2)]
        digest = compare(replay, backend, seed, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, programs, candidate))
            compare(replay, backend, seed, copies)
        cases = copies[0]["cases"]
        programs["config_sha256"] = replay.digest(programs.pop("config"))
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": seed.info, "calls": len(cases), "cases": cases, "sha256": digest,
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
