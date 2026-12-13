"""冻结 v5 加密库造数，先复现两份原版，再向独立副本交付候选并让 C 续写。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_virtual_objects.py")))
merge = SimpleNamespace(**runpy.run_path(str(HERE / "virtual_merge_fixture.py")))
base, lib, p, spec, keys = model.base, model.lib, model.p, model.plan, model.keys
cc, fx, share, first, target, sql = base.cc, base.fx, base.share, base.first, base.target, base.sql
PHASES, require, plan = base.PHASES, base.require, spec.plan


def batches(items):
    reads = []
    for item in items:
        if item["request"][0] in spec.WRITES:
            if reads:
                yield reads
                reads = []
            yield [item]
        else:
            reads.append(item)
    if reads:
        yield reads


def response(item, call, state, commits, end):
    if item.get("kind") == "view":
        alias = item["alias"]
        view = state.views[alias]
        value = lib.repo_fields(state.commits[alias], view["file_count"])
        value.update({"is-virtual": True, "store-id": view["origin"],
                      "origin-repo-id": view["origin"], "origin-path": view["path"]})
        stable = value.copy()
        for field in ("id", "repo-id", "last-modify", "last-modified", "head-cmmt-id", "root",
                      "random-key", "magic", "pwd-hash", "salt"):
            if stable[field] not in (None, ""):
                stable[field] = "$" + field
        return {"ret": value}, {"ret": stable}
    if item.get("kind") == "key":
        # 一个来源及其不同视图必须解出同一数据密钥，不能共用缓存条目。
        alias = item["alias"]
        source = spec.VIEWS.get(alias, alias)
        return lib.response(dict(item, alias=source), call, state, [], [])
    if item["name"] == "origin-event":
        origin = commits[-1]
        stamp = sql.in_window(json.loads(call["text"])["ret"]["ctime"], [origin["ctime"], end])
        msg = {"msg_type": "repo-update", "repo_id": origin["repo"], "commit_id": origin["head"]}
        state.symbols["event"] = {"content": json.dumps(msg), "ctime": stamp}
    return cc.substitute(item["raw"], state.symbols), item["raw"]


def continue_writing(server, db, state, call, initial):
    # 核对直接写入、来源回写和基准更新各自的可见顺序。只轮询读取，不重发写入。
    alias = spec.VIEWS["argon"]
    focused = SimpleNamespace(origin=state.symbols[alias],
                              views={"origin": state.origins[alias], "argon": state.views["argon"]})
    change = SimpleNamespace(changed=("argon", "origin"))
    before, rows = deepcopy(state.rows), initial
    deadline = time.monotonic() + 30
    while waiting := merge.pending(change, focused, rows):
        require(time.monotonic() < deadline, f"等待接管回写超时 {waiting}")
        time.sleep(1 if db is None else 0.15)
        rows = fx.poll(server, db)
    delta = server.run(HERE / "virtual_merge_probe.py", state.files)
    added = state.receive(delta["added"])
    commits = state.handoff(rows, added, call["window"], delta["time"])
    require(not added, "接管后存在多余对象")
    merge.immediate(before, initial, focused, [commits[0], dict(commits[1], alias="origin")])
    require(rows == state.rows, "接管后发布、回写、统计或映射不符")
    return commits, delta["time"]


def execute(api, server, db, phase, state, items, cases):
    require(fx.poll(server, db) == state.rows, f"{phase} 启动后业务行不符")
    for script in ("repo_trash_probe.py", "virtual_merge_probe.py", "library_keys_probe.py",
                   "encrypted_library_probe.py"):
        api.docker("cp", HERE / script, f"{server.container_id}:/tmp/{script}")
    payload = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
    payload.update(client_sha256=fx.CLIENT_SHA256, sample=fx.PAYLOAD, files=state.files)
    frames, commits, end = [], [], None
    for batch in batches(items):
        requests = cc.substitute([i["request"] for i in batch], state.symbols)
        method = requests[0][0]
        write = method in spec.WRITES
        if method == p.POST:
            api.docker("cp", fx.SAMPLE, f"{server.container_id}:{base.v1.INPUT}")
        payload.update(queries={} if db or write else first.sqlite_queries(), batch=[{"request": r} for r in requests])
        result = server.run(lib.PROBE, payload)
        if write:
            item, call = batch[0], result["calls"][0]
            rows = fx.poll(server, db)
            if phase == "after_c_handoff" and method == p.POST:
                commits, end = continue_writing(server, db, state, call, rows)
            else:
                previous = deepcopy(state.rows)
                state.apply(item, requests[0], call, rows, result["added"])
                fx.settled(server, db, previous, state.rows, rows, item["name"])
        else:
            require(not result["added"], f"{phase} 读取产生多余对象")
            if db:
                require(fx.poll(server, db) == state.rows, f"{phase} 读取改变业务行")
        for item, req, call in zip(batch, requests, result["calls"], strict=True):
            raw, stable = response(item, call, state, commits, end)
            cases.append(lib.record(api, phase, item, req, call, raw, stable))
            frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                           api.digest(call["typed"])])
            if call["rows"] is not None:
                require(call["rows"] == state.rows, f"{item['name']} 读取改变业务行")
    views = [state.commits[k] for k in state.views if k != "control"]
    source = spec.VIEWS["argon"]
    require(server.run(HERE / "encrypted_virtual_probe.py", {
        "password": state.symbols["password"], "payload_sha256": fx.PAYLOAD, "views": views,
        "block": {**state.block, **state.keys[source]}}) is True,
        f"{phase} 虚拟库校验字段或密文解码不符")
    return {"frames_sha256": api.digest(frames), "commits": commits}


def prepare(api, backend, tmp, programs, items, sql_dir):
    initial, snapshot, info = keys.restore(api, tmp, backend, sql_dir)
    root = tmp / "seed"
    root.mkdir()
    info.update(cases=[], payload_sha256=fx.PAYLOAD)
    with cc.sandbox(api, snapshot) as db:
        if db:
            info["mysql_uuid"] = keys.mysql_start(api, db, snapshot, info)
        state = model.State(api, initial, db)
        with api.CServer(initial, db) as server:
            info["process"] = fx.identify(api, server, db, programs, True)
            info.update(execute(api, server, db, "c_setup", state, items, info["cases"]))
            server.stop_and_export(root)
        info.update(state.export(api, root, db))
        snapshot = db.snapshot() if db else None
        info["database_sha256"] = hashlib.sha256(snapshot).hexdigest() if db else share.database(api, root, db)
        return SimpleNamespace(root=root, snapshot=snapshot, info=info, state=state)


def run_copy(api, seed, profile, programs, factory):
    with TemporaryDirectory(prefix="encrypted-virtual-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            report["mysql_uuid"] = keys.mysql_start(api, db, seed.snapshot, seed.info)
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "MySQL 实例与造数重复")
        state = deepcopy(seed.state)
        state.export(api, current, db)
        report["input_sha256"] = api.digest([share.database(api, current, db), seed.info["storage"]])
        require(report["input_sha256"] == api.digest([seed.info["database_sha256"], seed.info["storage"]]),
                "副本初始数据与停服快照不一致")
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db) as server:
                report["processes"].append(fx.identify(api, server, db, programs, original))
                details = execute(api, server, db, phase, state, profile[phase], report["cases"])
                server.stop_and_export(after)
            report["phases"][phase] = {**details, **state.export(api, after, db)}
            current = after
        return report


def compare(api, backend, seed, profile, copies):
    order = [(phase, phase + "-" + i["name"], i["request"][0]) for phase in PHASES for i in profile[phase]]
    ids = set()
    for copy in copies:
        phases = copy["phases"]
        require(tuple(phases) == PHASES and len(copy["processes"]) == len(PHASES)
                and [(c["phase"], c["name"], c["method"]) for c in copy["cases"]] == order, "调用、阶段或进程不完整")
        for phase, details in phases.items():
            require(details["views"].keys() == spec.VIEWS.keys() and details["origins"].keys() == set(spec.ORIGINS),
                    "来源或虚拟库清单不符")
            require(len(details["commits"]) == (2 if phase == "after_c_handoff" else 0), "接管续写提交不符")
        for first_phase, second in (PHASES[:2], PHASES[2:]):
            fields = ("origins", "views", "rows_sha256", "counters_sha256", "other_sha256", "storage")
            require(all(phases[first_phase][key] == phases[second][key] for key in fields), "重启改变业务状态")
        ids.update(v["repo"] for v in phases["steps"]["views"].values())
    require(len(ids) == len(spec.VIEWS) * len(copies), "不同副本复用虚拟库 ID")
    return cc.compare(api, copies, {"backend": backend, "container": seed.info["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    require(replay.file_sha256(fx.SAMPLE) == fx.PAYLOAD, "冻结文件摘要不符")
    profile, programs = plan(), {}
    with TemporaryDirectory(prefix="encrypted-virtual-source-") as tmp:
        seed = prepare(replay, backend, Path(tmp), programs, profile["c_setup"], sql_dir)
        copies = [run_copy(replay, seed, profile, programs, None) for _ in range(2)]
        digest = compare(replay, backend, seed, profile, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, profile, programs, candidate))
            compare(replay, backend, seed, profile, copies)
        cases = copies[0]["cases"]
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": seed.info, "calls": len(cases), "cases": cases, "sha256": digest,
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
