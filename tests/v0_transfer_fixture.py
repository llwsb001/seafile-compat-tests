"""同一后端上用两份 C 自比后，再将 v0/v1 传输快照交给候选及原版接管。"""

from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "v0_transfer_objects.py")))
base, v0, cross, fx, require = model.base, model.v0, model.cross, model.fx, model.require
keys, files, cc, PHASES, share, p = base.keys, base.files, base.cc, base.PHASES, base.share, base.p
A, B, P, E = model.ACTIVE
LENGTHS = (191, 94, 208, 102)


@dataclass(frozen=True)
class Transfer(base.Transfer):
    @property
    def changed(self):
        return (self.dst,) if self.src == self.dst else super().changed


tx = base.tx
COLD = (
    tx("locked-destination", A, E, "native.bin", "cold", reason="Failed to copy"),
    tx("locked-source", E, B, "sealed.txt", "cold", move=True, background=True, reason=cross.INTERNAL),
)
HOT = (
    Transfer("cancel-move", ("first.bin", "guard.bin"), ("discard", "unused"), source=P, destination=A,
             move=True, mode="tracked", reason="canceled", progress=(1, 2)),
    tx("no-folder", B, P, "peer.bin", "unpublished", path="/missing", move=True, background=True,
       progress=(1, 1), reason=cross.INTERNAL),
    Transfer("local-collision", ("native.bin",), ("native.bin",), source=A, destination=A,
             renamed=("native (1).bin",)),
    Transfer("local-move", ("native (1).bin",), ("本地.bin",), source=A, destination=A, path="/tree", move=True),
    tx("legacy-copy", A, B, "native.bin", "copied.bin", background=True),
    tx("import-wide", P, A, "wide.bin", "wide.bin"),
    Transfer("quota-equality", ("wide.bin", "native.bin"), ("large", "small"), source=A, destination=P,
             move=True, mode="tracked", reason="Quota is full"),
    tx("legacy-wide", A, B, "wide.bin", "multi.bin", move=True, background=True),
    tx("reuse-wide", P, A, "wide.bin", "second.bin", move=True),
    tx("export-tree", A, P, "tree", "目录", background=True, progress=(3, 3)),
    tx("legacy-tree", A, B, "tree", "old", move=True),
    tx("import-tree", P, A, "目录", "incoming", background=True, progress=(3, 3), move=True),
    tx("import-zero", P, A, "zero", "空文件", background=True),
    tx("export-overwrite", A, P, "native.bin", "guard.bin", move=True, replace=1),
    tx("encrypt", B, E, "multi.bin", "encrypted.bin", background=True),
    tx("decrypt-fresh", E, B, "fresh.bin", "clear.bin"),
    tx("decrypt", E, A, "encrypted.bin", "decrypted.bin"),
)
WRITES = {
    "steps": COLD + HOT,
    "after_restart": (),
    "after_c_handoff": (
        tx("C-legacy", B, A, "old", "returned", move=True),
        tx("C-decrypt", E, B, "encrypted.bin", "readable.bin", move=True),
        tx("C-export", A, P, "decrypted.bin", "returned.bin"),
        tx("C-encrypt", A, E, "second.bin", "another.bin", move=True),
    ),
    "verify": (),
}


class Session(base.Session):
    def delta(self):
        return self.server.run(HERE / "v0_transfer_probe.py", {
            "legacy": [self.state.symbols[a] for a in model.OLD], "previous": self.state.objects,
        })

    def links(self, tx, added):
        return [] if E in (tx.src, tx.dst) else cross.Session.links(self, tx, added)

    def seed(self):
        self.inspect((E,), unlock=True)
        state = self.state
        for spec in model.SEED:
            alias, parent, name, size = spec
            label = "seed-" + name
            if alias in model.OLD:
                req = ["seafile_post_dir", "$" + alias, parent, name, "$owner"] if size is None else [
                    p.POST, "$" + alias, model.v1.INPUT, parent, name, "$owner"]
                if size == 0:
                    req = [model.sql.POST, "$" + alias, parent, name, "$owner"]
                call, = self.call([{"request": req}], p.sample(size) if size is not None else None)
                rows = fx.poll(self.server, self.db)
                added = self.delta()["added"]
            else:
                req = [p.POST, "$" + alias, p.SOURCE + "0", parent, name, "$owner"]
                batch = [{"request": cc.substitute(req, state.symbols)}]
                result, rows = self.helper.probe(batch, SimpleNamespace(sizes=(size,)))
                call, = result["calls"]
                added = result["added"]
            self.helper.check(label, req, call, {"ret": 0})
            before = deepcopy(state.rows)
            commit = state.seed(spec, added, rows, call["window"])
            fx.settled(self.server, self.db, before, state.rows, rows, label)
            event, drained = self.helper.probe([{"request": p.POP}] * 2)[0]["calls"]
            self.helper.check(label + "-event", p.POP, event, files.event(commit, call["window"], event),
                              {"ret": {"content": "$update", "ctime": "$time"}})
            self.helper.check(label + "-drained", p.POP, drained, {"ret": None})
            self.writes.append(commit)
        req = ["set_user_quota", "$owner", model.QUOTA]
        call, = self.call([{"request": req}])
        self.helper.check("set-quota", req, call, {"ret": 0})
        model.sql.insert(state.rows, state.counters, "UserQuota", state.symbols["owner"], model.QUOTA)
        self.helper.reads([("quota", ["get_user_quota", "$owner"], {"ret": model.QUOTA}),
                           ("usage", ["seafile_get_user_quota_usage", "$owner"], {"ret": model.USAGE})])

    def readback(self, prefix):
        state = self.state
        steps = [(prefix + "-drained", p.POP, {"ret": None})]
        for alias in model.ACTIVE:
            label, rid = prefix + "-" + alias, "$" + alias
            view = state.views[alias]
            state.symbols["root-" + alias] = view["root"]
            steps += [(label + "-stats", ["seafile_server_repo_size", rid], {"ret": view["size"]}),
                      (label + "-bytes", ["seafile_get_dir_size", rid, view["storage_version"], "$root-" + alias],
                       {"ret": view["logical_size"]})]
            ids = {name: e["id"] for name, e in model.m.leaves(state.entries[alias], state.trees)}
            ids.update({name: None for name in state.deleted[alias]})
            for name, oid in sorted(ids.items()):
                steps.append((label + name, [p.LOOKUP, rid, name], {"ret": oid}))
            for i, item in enumerate(state.indexed[alias]):
                fid = item["id"]
                blocks = "".join(b["id"] + "\n" for b in item["blocks"])
                steps += [(f"{label}-size-{i}", ["seafile_get_file_size", rid, view["storage_version"], fid],
                           {"ret": item["size"]}),
                          (f"{label}-blocks-{i}", ["seafile_list_file_blocks", rid, fid, 0, -1], {"ret": blocks})]
        # 同一个 v1 文件 ID 在两个库分别指向原始二进制和压缩 JSON，不能仅凭 ID 推断格式。
        wide = state.expected[P][p.LARGE]["id"]
        for alias, wrong in ((A, 1), (P, 0)):
            steps.append((prefix + "-wrong-version-" + alias, ["seafile_get_file_size", "$" + alias, wrong, wide],
                          {"ret": -1, "err_code": 504, "err_msg": "failed to read file size"}))
        self.helper.reads(steps)

    def execute(self):
        self.helper.reads([("initial-no-event", p.POP, {"ret": None})])
        if self.phase == "c_setup":
            self.seed()
        else:
            if self.phase == "steps":
                for change in COLD:
                    self.transfer(change)
            self.inspect((E,), unlock=True)
            if self.phase == "after_c_handoff":
                self.readback("C-opens")
            for change in HOT if self.phase == "steps" else WRITES[self.phase]:
                self.transfer(change)
            if self.writes:
                self.inspect((E,), unlock=False)
            self.readback("final")
        return {"before": self.before, "writes": self.writes, "frames_sha256": self.api.digest(self.frames)}


def prepare(api, backend, tmp, programs, sql_dir):
    profile = keys.plan(api)
    initial, snapshot, info = keys.restore(api, tmp, backend, sql_dir)
    empty, root = tmp / "empty", tmp / "seed"
    empty.mkdir()
    root.mkdir()
    specs = {E: next(s for s in profile.steps["steps"] if s["name"] == E + "-key")}
    with cc.sandbox(api, snapshot) as db:
        if db:
            info["mysql_uuid"] = keys.mysql_start(api, db, snapshot, info)
        info["bootstrap"] = v0.create_empty(api, initial, db, empty, programs, profile.symbols, model.OLD)
        state = model.State(api, empty, db, profile.symbols)
        info["cases"] = []
        with api.CServer(empty, db) as server:
            info["process"] = fx.identify(api, server, db, programs, True)
            info.update(Session(api, server, db, state, "c_setup", info["cases"], specs).execute())
            server.stop_and_export(root)
        info.update(state.export(api, root, db))
        info["database_sha256"] = api.digest([state.rows, state.other, state.counters])
        return SimpleNamespace(root=root, snapshot=db.snapshot() if db else None, info=info, state=state, specs=specs)


def run_copy(api, seed, programs, factory):
    with TemporaryDirectory(prefix="v0-transfer-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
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
    require(len(source["cases"]) == 37 and len(source["bootstrap"]["cases"]) == 2, "原版造数步骤缺失")
    for copy in copies:
        phases = copy["phases"]
        require(source["bootstrap"]["process"]["container"] not in
                {source["process"]["container"], *(process["container"] for process in copy["processes"])},
                "复用了原版建库进程")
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
            require(row["fs_blocks_sha256"] == copies[0]["phases"][phase]["fs_blocks_sha256"],
                    "副本间 FS 或块的物理摘要不符")
            before = row["views"]
        for first, second in (PHASES[:2], PHASES[2:]):
            require(all(phases[first][k] == phases[second][k] for k in
                        ("storage", "views", "files", "rows_sha256", "other_sha256", "counters_sha256",
                         "fs_blocks_sha256")),
                    "重启后对象、业务行或主键改变")
    return cc.compare(api, copies, {"backend": backend, "container": source["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    programs = {}
    with TemporaryDirectory(prefix="v0-transfer-source-") as tmp:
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
