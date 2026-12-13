"""双份同端 C 自比通过后，将 v0 普通与加密库交给候选，再由原版接管和重启。"""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "v0_write_state.py")))
p, v0, files, keys = model.p, model.v0, model.files, model.keys
fx, cc, PHASES, require = files.fx, files.cc, files.PHASES, files.require
expected_decoded = runpy.run_path(str(HERE / "read_rpc_matrix.py"))["expected_decoded"]
POP = files.p.POP
LENGTHS = (156, 93, 213, 111)


def dirent(name, entry):
    return {"obj-id": entry["id"], "obj-name": name, "mode": entry["mode"], "version": 0,
            "mtime": 0, "size": 0, "modifier": None, "permission": None, "is-locked": False,
            "lock-owner": None, "lock-time": 0, "is-shared": False}


def history_row(commit):
    return {"id": commit["commit_id"], "creator-name": commit["creator_name"], "creator": v0.ZERO,
            "desc": commit["description"], "ctime": commit["ctime"], "parent-id": commit["parent_id"],
            "second-parent-id": None, "repo-id": commit["repo_id"], "root-id": commit["root_id"],
            "version": 0, "new-merge": False, "conflict": False, "rev-file-id": None, "rev-file-size": 0,
            "rev-renamed-old-path": None, "device-name": None, "client-version": None, "next-start-commit": None}


def record(api, phase, name, req, symbols, call, raw, stable=None):
    def decode(value):
        return None if req[0] == p.MULTI else expected_decoded(req[0], value)

    require(call["request"] == api.digest(cc.substitute(req, symbols)), f"{name} 请求不符")
    require(call["text"] == fx.first.compact(raw), f"{name} 原始响应不符")
    require(api.canonical(call["typed"]) == api.canonical(decode(raw)), f"{name} 原客户端解码不符")
    fixed = raw if stable is None else stable
    return {"phase": phase, "name": phase + "-" + name, "method": req[0], "request": api.digest(req),
            "raw": sha256(fx.first.compact(fixed).encode()).hexdigest(), "error": raw.get("err_code"),
            "decoded": None if req[0] == p.MULTI else api.digest(decode(fixed))}


class Session(files.Session):
    def __init__(self, api, server, db, phase, state, cases):
        super().__init__(api, server, db, phase, state, {}, cases)
        for name in ("v0_objects.py", "v0_write_plan.py", "encrypted_files_probe.py"):
            api.docker("cp", HERE / name, f"{server.container_id}:/tmp/{name}")

    def probe(self, batch, step=None):
        inputs = step.sizes if step else ()
        actual = self.server.run(HERE / "v0_write_probe.py", {"identity": self.identity, "batch": batch,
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
        items = [{"request": cc.substitute(req, self.state.symbols)} for _, req, _ in steps]
        actual, _ = self.probe(items)
        for (name, req, fixed), call in zip(steps, actual["calls"], strict=True):
            self.check(name, req, call, cc.substitute(fixed, self.state.symbols), fixed)

    def inspect(self, prefix):
        state = self.state
        req = [files.p.GET, "$" + p.SEALED, "$owner"]
        batch = [{"request": cc.substitute(req, state.symbols), "password": state.symbols["password"],
                  "head": state.history[p.SEALED][0][0]["commit_id"], "sizes": model.SIZES,
                  "readback": [f["size"] for f in state.indexed[p.SEALED]]}]
        actual, _ = self.probe(batch)
        call, = actual["calls"]
        self.check(prefix + "-decrypt", req, call, {"ret": {"key": {"length": 64}, "iv": {"length": 32}}})
        state.register(model.SIZES, call["files"])

    def write(self, alias, step):
        req = step.request(alias)
        state, label = self.state, alias + "-" + step.label
        batch = [{"request": cc.substitute(req, state.symbols)}]
        result, rows = self.probe(batch, step)
        call, = result["calls"]
        ids = {n: f["id"] for n, f in state.expected[alias].items()}
        fixed = {n: f"${alias}-file-{n}" if n and alias == p.SEALED else oid for n, oid in ids.items()}
        self.check(label, req, call, step.response(ids), step.response(fixed))
        self.cases[-1].update(sources_sha256=self.api.digest(result["sources"]))
        previous = deepcopy(state.rows)
        write = state.apply(alias, step, result["added"], rows, call["window"])
        fx.settled(self.server, self.db, previous, state.rows, rows, label)
        events, _ = self.probe([{"request": POP}] * (2 if write else 1))
        if write:
            update = events["calls"][0]
            self.check(label + "-event", POP, update, files.event(write, call["window"], update),
                       {"ret": {"content": "$update", "ctime": "$time"}})
            self.writes.append(write)
        self.check(label + "-drained", POP, events["calls"][-1], {"ret": None})

    def readback(self, prefix):
        steps = [(prefix + "-no-event", POP, {"ret": None})]
        state = self.state
        for alias in p.ALIASES:
            rid, label = "$" + alias, prefix + "-" + alias

            def bind(key, value):
                symbol = label + "-" + key
                state.symbols[symbol] = value
                return "$" + symbol

            def read(name, req, value):
                steps.append((label + "-" + name, req, {"ret": value}))

            for i, (commit, view) in enumerate(state.history[alias]):
                row = history_row(commit)
                for k in ("id", "creator-name", "ctime", "parent-id", "repo-id", "root-id"):
                    if row[k] is not None:
                        row[k] = bind(f"{i}-{k}", row[k])
                read(f"commit-{i}", ["seafile_get_commit", rid, 0, row["id"]], row)
                read(f"size-{i}", ["seafile_get_dir_size", rid, 0, row["root-id"]], view["logical_size"])
            read("stat", ["seafile_server_repo_size", rid], 0)
            for parent, entries in state.trees[alias].items():
                listed = []
                for name in sorted(entries, reverse=True):
                    item = dirent(name, entries[name])
                    path = parent.rstrip("/") + "/" + name
                    item["obj-id"] = bind("path-" + path, item["obj-id"])
                    listed.append(item)
                    lookup = "seafile_get_dir_id_by_path" if item["mode"] == v0.DIR else files.p.LOOKUP
                    read("lookup-" + path, [lookup, rid, path], item["obj-id"])
                read("list-" + parent, ["seafile_list_dir_by_path", rid, row["id"], parent], listed or None)
            for name in (p.DEMO, "删除", "孤立", "缺失"):
                read("absent-" + name, [files.p.LOOKUP, rid, p.FOLDER + "/" + name], None)
            for file in state.indexed[alias]:
                size = file["size"]
                oid = bind(f"file-{size}", file["id"])
                blocks = "".join(b["id"] + "\n" for b in file["blocks"])
                read(f"length-{size}", ["seafile_get_file_size", rid, 0, oid], size)
                read(f"blocks-{size}", ["seafile_list_file_blocks", rid, oid, 0, -1], bind(f"ids-{size}", blocks))
        self.reads(steps)

    def execute(self):
        before = deepcopy(self.state.views)
        sealed = "$" + p.SEALED
        self.reads([("start-queue", POP, {"ret": None}),
                    ("cold", ["seafile_is_passwd_set", sealed, "$owner"], {"ret": 0})])
        if self.phase == "steps":
            self.write(p.SEALED, p.LOCKED)
        self.reads([("unlock", [files.p.SET, sealed, "$owner", "$password"], {"ret": 0})])
        self.inspect("open")
        if self.phase == "after_c_handoff":
            self.readback("C-opens")
        for alias, step in p.writes(self.phase):
            self.write(alias, step)
        if self.writes:
            self.inspect("close")
        self.readback("final")
        return {"before": before, "writes": self.writes, "frames_sha256": self.api.digest(self.frames)}


def prepare(api, backend, tmp, programs, sql_dir):
    symbols = keys.plan(api).symbols
    initial, snapshot, info = keys.restore(api, tmp, backend, sql_dir)
    root = tmp / "seed"
    root.mkdir()
    with cc.sandbox(api, snapshot) as db:
        if db:
            info["mysql_uuid"] = keys.mysql_start(api, db, snapshot, info)
        info.update(v0.create_empty(api, initial, db, root, programs, symbols, p.ALIASES, encrypted=(p.SEALED,)))
        state = model.State(api, root, db, symbols)
        info.update(state.export(api, root, db))
        info["database_sha256"] = api.digest([state.rows, state.other, state.counters])
        return SimpleNamespace(root=root, snapshot=db.snapshot() if db else None, info=info, state=state)


def run_copy(api, seed, programs, factory):
    with TemporaryDirectory(prefix="v0-write-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            report["mysql_uuid"] = keys.mysql_start(api, db, seed.snapshot, seed.info)
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "复用造数实例")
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
                row = Session(api, server, db, phase, state, report["cases"]).execute()
                server.stop_and_export(after)
            report["phases"][phase] = {**row, **state.export(api, after, db)}
            current = after
        return report


def compare(api, backend, seed, copies):
    source = seed.info
    order = [phase for phase, length in zip(PHASES, LENGTHS, strict=True) for _ in range(length)]
    require([c["name"] for c in source["cases"]] == ["create-" + alias for alias in p.ALIASES],
            "原版引导步骤不符")
    for copy in copies:
        require([c["phase"] for c in copy["cases"]] == order, "四阶段固定调用不完整")
        require(copy["input_sha256"] == api.digest([source["database_sha256"], source["storage"]]),
                "输入不是原版引导的停写快照")
        phases = copy["phases"]
        require(tuple(phases) == PHASES and len(copy["processes"]) == 4, "重启或接管阶段缺失")
        before = source["views"]
        for phase, row in phases.items():
            expected = [(a, step.label) for a, step in p.writes(phase) if step.publishes]
            require(row["before"] == before and [(w["alias"], w["label"]) for w in row["writes"]] == expected,
                    "阶段输入或提交次序不符")
            reference = copies[0]["phases"][phase]
            require(row["files"] == reference["files"]
                    and [w["root"] for w in row["writes"]] == [w["root"] for w in reference["writes"]],
                    "副本间目录、文件、块或顺序不符")
            before = row["views"]
        for first, second in (PHASES[:2], PHASES[2:]):
            require(all(phases[first][k] == phases[second][k] for k in
                        ("storage", "views", "files", "rows_sha256", "other_sha256", "counters_sha256")),
                    "重启改变业务行或对象")
    return cc.compare(api, copies, {"backend": backend, "container": source["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == files.share.REVISION and backend in ("sqlite", "mysql"), "基线或后端不符")
    programs = {}
    with TemporaryDirectory(prefix="v0-write-source-") as tmp:
        seed = prepare(replay, backend, Path(tmp), programs, sql_dir)
        copies = [run_copy(replay, seed, programs, None) for _ in range(2)]
        digest = compare(replay, backend, seed, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, programs, candidate))
            compare(replay, backend, seed, copies)
        cases = copies[0]["cases"]
        programs["config_sha256"] = replay.digest(programs.pop("config"))
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": files.share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": seed.info, "calls": len(cases), "cases": cases, "sha256": digest,
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
