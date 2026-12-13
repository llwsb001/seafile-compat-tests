"""加密库未解锁、解锁和改密后的路径写入、历史恢复，以及停服交接。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import secrets
import shutil
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_paths_objects.py")))
plan, v, p, fx, require = model.plan, model.virtual, model.p, model.fx, model.require
cc, share, keys, PHASES = v.cc, v.share, v.keys, v.PHASES
ALIAS, ORIGIN, VIEW = plan.ALIAS, plan.ORIGIN, plan.VIEW
ALIASES = (ALIAS, ORIGIN, VIEW)


class Session:
    def __init__(self, api, server, db, state, phase, cases):
        self.api, self.server, self.db = api, server, db
        self.state, self.phase, self.cases = state, phase, cases
        self.writes, self.frames = [], []
        require(fx.poll(server, db) == state.rows, f"{phase} 启动改变业务行")
        for script in ("repo_trash", "virtual_merge", "library_keys", "encrypted_library", "encrypted_virtual"):
            path = HERE / (script + "_probe.py")
            api.docker("cp", path, f"{server.container_id}:/tmp/{path.name}")
        self.identity = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
        self.identity.update(client_sha256=fx.CLIENT_SHA256, sample=fx.PAYLOAD)

    def batch(self, items, *, write=False):
        requests = cc.substitute([item["request"] for item in items], self.state.symbols)
        result = self.server.run(v.lib.PROBE, dict(self.identity, queries={}, files=self.state.files,
                                                   batch=[{"request": req} for req in requests]))
        for item, req, call in zip(items, requests, result["calls"], strict=True):
            raw, stable = v.response(item, call, self.state, [], None)
            self.cases.append(v.lib.record(self.api, self.phase, item, req, call, raw, stable))
            self.frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                                self.api.digest(call["typed"])])
        rows = fx.poll(self.server, self.db)
        if not write:
            require(not result["added"] and rows == self.state.rows, f"{items[0]['name']} 读取改变行或对象")
        return result, rows

    def notices(self, label, write=None, end=None):
        items = [p.step(label + "-drained", p.POP, None)]
        if write:
            # 事件秒值从实际帧取得，验证其归属、顺序与发送窗口后再折叠。
            items.insert(0, p.step(label + "-event", p.POP, kind="event", alias=write["alias"]))
        result = self.server.run(v.lib.PROBE, dict(self.identity, queries={}, files=self.state.files,
                                                   batch=[{"request": p.POP} for _ in items]))
        require(not result["added"] and fx.poll(self.server, self.db) == self.state.rows, "取事件改变行或对象")
        for item, call in zip(items, result["calls"], strict=True):
            raw, stable = v.lib.response(item, call, self.state, [write], [[write["ctime"], end]] if write else [])
            self.cases.append(v.lib.record(self.api, self.phase, item, p.POP, call, raw, stable))
            self.frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                                self.api.digest(call["typed"])])

    def path(self, step):
        req = step.request(self.state.history if isinstance(step, plan.Restore) else "$" + ALIAS)
        req[1] = "$" + ALIAS
        if isinstance(step, plan.Restore):
            req[2] = "$old" if step.source == "old" else step.source
        self.change(step, req)

    def change(self, step, request):
        item = {"name": step.name, "request": request, "raw": step.expected()}
        before = deepcopy(self.state.rows)
        result, rows = self.batch([item], write=True)
        call, = result["calls"]
        write = self.state.history.apply(self.state, step, call["window"], rows, result["added"])
        fx.settled(self.server, self.db, before, self.state.rows, rows, step.name)
        if write:
            write["added_fs"] = sum(key.startswith("fs/") for key in result["added"])
            self.writes.append(write)
        self.notices(step.name, write, call["window"][1])

    def view(self):
        item = p.step("view-empty-write", [plan.paths.EMPTY, "$" + VIEW, "/", "pending", p.OWNER])
        state = self.state
        before = deepcopy(state.rows)
        result, initial = self.batch([item], write=True)
        call, = result["calls"]
        focused = SimpleNamespace(origin=state.symbols[ORIGIN],
                                  views={"origin": state.origins[ORIGIN], VIEW: state.views[VIEW]})
        change = SimpleNamespace(changed=(VIEW, "origin"))
        deadline, rows = time.monotonic() + 30, initial
        while waiting := v.merge.pending(change, focused, rows):
            require(time.monotonic() < deadline, f"视图回写超时 {waiting}")
            time.sleep(0.15 if self.db else 1)
            rows = fx.poll(self.server, self.db)
        delta = self.server.run(HERE / "virtual_merge_probe.py", state.files)
        require(result["added"].items() <= delta["added"].items(), "回写改动已发布对象")
        direct, origin = model.merge_view(state, call["window"], delta["time"], rows, delta["added"])
        v.merge.immediate(before, initial, focused, [direct, dict(origin, alias="origin")])
        require(state.rows == rows, "回写统计、分支或基准不符")
        direct["added_fs"] = origin["added_fs"] = 1
        self.writes.extend([direct, origin])
        self.notices(item["name"], origin, delta["time"])

    def inspect(self):
        self.batch([
            p.error("retired", [p.SET, "$" + ALIAS, p.OWNER, "$password"], "Incorrect password", 500),
            *p.unlock("changed", ALIAS, "$new"),
            *p.unlock("independent", ORIGIN, "$password"),
            p.step("view-still-locked", [p.IS_SET, "$" + VIEW, p.OWNER]),
            *p.unlock("view", VIEW, "$password"),
            *plan.inspect(self.phase),
        ])
        # 每次都先实际 GET，并与冻结摘要核对。不同库、重启和接管分别验证。
        state = self.state
        libraries = []
        for alias in ALIASES:
            source = v.spec.VIEWS.get(alias, alias)
            libraries.append({**state.specs[source], "commit": state.commits[alias],
                              "password": state.symbols["new" if alias == ALIAS else "password"],
                              "material": state.keys[source]})
        require(self.server.run(HERE / "encrypted_paths_probe.py", {
            "libraries": libraries, "block": {**state.block, **state.keys[ALIAS]}, "payload_sha256": fx.PAYLOAD,
        }) is True, "当前封装或恢复的密文无法解出原内容")

    def execute(self):
        self.batch([p.step("no-event", p.POP, None), *(item for a in ALIASES for item in p.cold(a))])
        if self.phase == "steps":
            for step in plan.locked():
                self.path(step)
            self.view()
            self.batch([*(p.step(a + "-still-locked", [p.IS_SET, "$" + a, p.OWNER]) for a in ALIASES),
                        *p.unlock("old", ALIAS, "$password")])
            for step in plan.unlocked():
                self.path(step)
            change = plan.Step("change", p.CHANGE, "/", "", "/")
            self.change(change, [p.CHANGE, "$" + ALIAS, "$password", "$new", p.OWNER])
            self.batch([p.key("immediate", ALIAS)])
            for step in plan.changed():
                self.path(step)
        self.inspect()
        if self.phase == "after_c_handoff":
            self.api.docker("cp", fx.SAMPLE, f"{self.server.container_id}:{plan.v1.INPUT}")
            self.path(plan.Step("continued", p.POST, "/", "continued.txt", "/continued.txt"))
            self.batch([p.step("continued-read", [v.first.LOOKUP, "$" + ALIAS, "/continued.txt"], "$file")])
        return {"frames_sha256": self.api.digest(self.frames), "writes": self.writes, "decrypted": list(ALIASES)}


def run_copy(api, seed, programs, factory):
    with TemporaryDirectory(prefix="encrypted-paths-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            report["mysql_uuid"] = keys.mysql_start(api, db, seed.snapshot, seed.info)
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "复用造数实例")
        state = deepcopy(seed.state)
        first = state.export(api, current, db)
        report["input_sha256"] = api.digest([share.database(api, current, db), first["storage"]])
        require(report["input_sha256"] == api.digest([seed.info["database_sha256"], seed.info["storage"]]),
                "起始输入偏离造数快照")
        state.history = model.History(state, current)
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db) as server:
                report["processes"].append(fx.identify(api, server, db, programs, original))
                row = Session(api, server, db, state, phase, report["cases"]).execute()
                server.stop_and_export(after)
            report["phases"][phase] = {**row, **state.export(api, after, db)}
            current = after
        return report


def compare(api, backend, seed, copies):
    require(len(copies) in (2, 3), "原版自比副本不足")
    original = seed.info["process"]["sha256"]
    writes = [s.name for s in plan.locked() if s.publishes] + ["view-empty-write", "writeback"]
    writes += [s.name for s in plan.unlocked()] + ["change"] + [s.name for s in plan.changed() if s.publishes]
    for index, copy in enumerate(copies):
        phases = copy["phases"]
        programs = [proc["sha256"] for proc in copy["processes"]]
        require(tuple(phases) == PHASES and len(programs) == 4 and programs[2:] == [original] * 2
                and programs[0] == programs[1] and (programs[0] == original) == (index < 2), "进程或交接顺序不符")
        for phase, labels in zip(PHASES, (writes, [], ["continued"], []), strict=True):
            row = phases[phase]
            require([w["label"] for w in row["writes"]] == labels and row["decrypted"] == list(ALIASES),
                    "缺失写入或解密")
            require(all((w["alias"] == VIEW) == (w["event_ctime"] is None) for w in row["writes"]),
                    "事件归属不符")
        for a, b in (PHASES[:2], PHASES[2:]):
            fields = ("origins", "views", "rows_sha256", "other_sha256", "counters_sha256", "storage")
            require(all(phases[a][k] == phases[b][k] for k in fields), "只读重启改变持久化状态")
    return cc.compare(api, copies, {"backend": backend, "container": seed.info["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "基线或后端不符")
    require(replay.file_sha256(fx.SAMPLE) == fx.PAYLOAD, "冻结写入样本不符")
    programs = {}
    with TemporaryDirectory(prefix="encrypted-paths-") as tmp:
        seed = v.prepare(replay, backend, Path(tmp), programs, plan.setup(), sql_dir)
        seed.info["old_ctime"] = seed.state.commits[ALIAS]["ctime"]
        seed.state.symbols["new"] = secrets.token_hex(16)
        profile = keys.plan(replay)
        seed.state.specs = {alias: next(i for i in profile.steps["steps"] if i["name"] == alias + "-key")
                            for alias in (ALIAS, ORIGIN)}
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
