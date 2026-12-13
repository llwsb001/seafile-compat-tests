"""同端两份原版、候选、重启与原版接管，回放六种冻结加密库上的文件写入。"""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_files_objects.py")))
p, keys, fx, cc, require = model.p, model.keys, model.fx, model.cc, model.require
first, PHASES, share = fx.first, fx.PHASES, fx.share
PROBE = HERE / "encrypted_files_probe.py"


def decode(method, raw):
    if method == p.MULTI:
        return None
    if "err_code" in raw:
        return {"error": raw["err_msg"]}
    return raw


def record(api, phase, name, req, symbols, call, expected, stable=None):
    method = req[0]
    require(call["request"] == api.digest(cc.substitute(req, symbols)), f"{name} 请求不符")
    require(call["text"] == first.compact(expected), f"{name} 原始响应不符")
    require(api.canonical(call["typed"]) == api.canonical(decode(method, expected)), f"{name} 客户端解码不符")
    stable = expected if stable is None else stable
    return {"phase": phase, "name": phase + "-" + name, "method": method, "request": api.digest(req),
            "raw": sha256(first.compact(stable).encode()).hexdigest(), "error": expected.get("err_code"),
            "decoded": None if method == p.MULTI else api.digest(decode(method, stable))}


def event(write, window, call):
    stamp = fx.sql.in_window(json.loads(call["text"])["ret"]["ctime"], window)
    require(write["ctime"] <= stamp <= call["window"][0], "更新事件与提交时间不符")
    write["event_ctime"] = stamp
    message = json.dumps({"msg_type": "repo-update", "repo_id": write["repo"], "commit_id": write["head"]})
    return {"ret": {"content": message, "ctime": stamp}}


class Session:
    def __init__(self, api, server, db, phase, state, specs, cases):
        self.api, self.server, self.db, self.phase = api, server, db, phase
        self.state, self.specs, self.cases = state, specs, cases
        self.frames, self.writes = [], []
        for script in ("library_keys_probe", "repo_create_probe", "encrypted_files_plan"):
            api.docker("cp", HERE / (script + ".py"), f"{server.container_id}:/tmp/{script}.py")
        self.identity = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
        self.identity["client_sha256"] = fx.CLIENT_SHA256

    def probe(self, batch, step=None):
        inputs = step.sizes if step else ()
        actual = self.server.run(PROBE, {"identity": self.identity, "batch": batch,
                                         "files": self.state.objects, "inputs": inputs})
        sources = {str(i): sha256(p.sample(n)).hexdigest() for i, n in enumerate(inputs) if n is not None}
        require(actual["sources"] == sources and len(actual["calls"]) == len(batch), "来源文件或 RPC 次数不符")
        rows = fx.poll(self.server, self.db)
        if not step:
            require(not actual["added"] and rows == self.state.rows, "只读调用改变了数据库或对象")
        for call in actual["calls"]:
            self.frames.append([call["request"], sha256(call["text"].encode()).hexdigest(),
                                self.api.digest(call["typed"])])
        return actual, rows

    def check(self, name, req, call, raw, stable=None):
        self.cases.append(record(self.api, self.phase, name, req, self.state.symbols, call, raw, stable))

    def reads(self, steps):
        batch = []
        for name, req, expected in steps:
            item = {"request": cc.substitute(req, self.state.symbols)}
            if req[0] == p.GET:
                alias = req[1][1:]
                spec = self.specs[alias]
                require(item["request"] == spec["request"], "读密钥请求与冻结样本不符")
                known = [f["size"] for f in self.state.indexed[alias]]
                item.update(decrypt=spec["decrypt"], expected=spec["expected"], readback=known,
                            sizes=sorted(set(known) | set(p.planned_sizes(alias, self.phase))))
            batch.append(item)
        result, _ = self.probe(batch)
        for (name, req, expected), item, call in zip(steps, batch, result["calls"], strict=True):
            if req[0] == p.GET:
                self.state.register(req[1][1:], item["sizes"], call["files"])
                expected = item["expected"]["raw"]
            self.check(name, req, call, expected)

    def inspect(self, unlock):
        steps = []
        for alias in p.ALIASES:
            rid = "$" + alias
            if unlock:
                steps.extend([(alias + "-cold", ["seafile_is_passwd_set", rid, "$owner"], {"ret": 0}),
                              (alias + "-unlock", [p.SET, rid, "$owner", "$password"], {"ret": 0})])
            prefix = ("open-" if unlock else "close-") + alias
            steps.append((prefix + "-decrypt", [p.GET, rid, "$owner"], None))
            for name, entry in sorted(self.state.entries[alias].items()):
                steps.append((prefix + "-" + name, [p.LOOKUP, rid, "/" + name], {"ret": entry["id"]}))
        self.reads(steps)

    def upload(self, step):
        state, label = self.state, step.label
        req = step.request()
        batch = [{"request": cc.substitute(req, state.symbols)}]
        result, rows = self.probe(batch, step)
        call, = result["calls"]
        self.check(label, req, call, step.response(state.expected[step.alias]))
        self.cases[-1].update(sources_sha256=self.api.digest(result["sources"]))
        previous = deepcopy(state.rows)
        write = state.upload(step, result["added"], rows, call["window"])
        fx.settled(self.server, self.db, previous, state.rows, rows, label)
        batch = [{"request": p.POP}] * (2 if write else 1)
        events, _ = self.probe(batch)
        if write:
            update = events["calls"][0]
            self.check(label + "-event", p.POP, update, event(write, call["window"], update),
                       {"ret": {"content": "$update", "ctime": "$time"}})
            self.writes.append(write)
        self.check(label + "-drained", p.POP, events["calls"][-1], {"ret": None})

    def execute(self):
        before = deepcopy(self.state.views)
        self.reads([("no-event", p.POP, {"ret": None})])
        if self.phase == "steps":
            for step in p.cold():
                self.upload(step)
            self.reads([("wrong", [p.SET, "$v1", "$owner", "$wrong"],
                         {"ret": -1, "err_code": 500, "err_msg": "Incorrect password"})])
        self.inspect(True)
        if self.phase == "steps":
            self.reads([("unset", [p.UNSET, "$v1", "$owner"], {"ret": 0})])
            self.upload(p.Upload("unset-post", "v1", p.POST, (18,), error=p.LOCKED))
            self.reads([("reset", [p.SET, "$v1", "$owner", "$password"], {"ret": 0})])
        for step in p.writes(self.phase):
            self.upload(step)
        if self.writes:
            self.inspect(False)
        return {"before": before, "writes": self.writes, "frames_sha256": self.api.digest(self.frames)}


def prepare(api, backend, tmp, profile, programs, sql_dir):
    initial, snapshot, info = keys.restore(api, tmp, backend, sql_dir)
    root = tmp / "seed"
    root.mkdir()
    specs = {alias: next(s for s in profile.steps["steps"] if s["name"] == alias + "-key") for alias in p.ALIASES}
    with cc.sandbox(api, snapshot) as db:
        if db:
            info["mysql_uuid"] = keys.mysql_start(api, db, snapshot, info)
        state = model.State(api, initial, db, profile.symbols)
        info["cases"] = []
        with api.CServer(initial, db) as server:
            info["process"] = fx.identify(api, server, db, programs, True)
            info.update(Session(api, server, db, "c_setup", state, specs, info["cases"]).execute())
            server.stop_and_export(root)
        info.update(state.export(api, root, db))
        info["database_sha256"] = api.digest([state.rows, state.other, state.counters])
        return SimpleNamespace(root=root, snapshot=db.snapshot() if db else None, info=info, state=state, specs=specs)


def run_copy(api, seed, programs, factory):
    with TemporaryDirectory(prefix="encrypted-files-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            report["mysql_uuid"] = keys.mysql_start(api, db, seed.snapshot, seed.info)
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "副本复用造数实例")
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
                row = Session(api, server, db, phase, state, seed.specs, report["cases"]).execute()
                server.stop_and_export(after)
            report["phases"][phase] = {**row, **state.export(api, after, db)}
            current = after
        return report


def compare(api, backend, seed, copies):
    for copy in copies:
        phases = copy["phases"]
        require(tuple(phases) == PHASES and len(copy["processes"]) == 4, "重启或接管步骤缺失")
        before, files = seed.info["views"], seed.info["files"]
        for phase, row in phases.items():
            require(row["before"] == before and [w["label"] for w in row["writes"]]
                    == [s.label for s in p.writes(phase) if s.output], "写入顺序或阶段输入不符")
            if not row["writes"]:
                require(row["views"] == before and row["files"] == files, "重启改变文件或分支")
            before, files = row["views"], row["files"]
        for first_copy, second in (PHASES[:2], PHASES[2:]):
            require(all(phases[first_copy][k] == phases[second][k] for k in
                        ("storage", "rows_sha256", "other_sha256", "counters_sha256")), "重启改变持久化状态")
        require(all(copy["phases"][phase]["files"] == copies[0]["phases"][phase]["files"] for phase in PHASES),
                "副本间文件明文、块密文或顺序不符")
    return cc.compare(api, copies, {"backend": backend, "container": seed.info["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "基线或后端不符")
    programs = {}
    with TemporaryDirectory(prefix="encrypted-files-source-") as tmp:
        seed = prepare(replay, backend, Path(tmp), keys.plan(replay), programs, sql_dir)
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
