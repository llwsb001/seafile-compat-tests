"""同端两份原版与可选 Rust 逐步对照加密建库、改密、哈希升级和原版接管。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_library_objects.py")))
p, base = model.p, model.base
sql, first, cc, share, fx = base.sql, base.first, base.cc, base.share, base.fx
PHASES, require, plan = base.PHASES, base.require, p.plan
PROBE = HERE / "encrypted_library_probe.py"


def repo_fields(obj, count):
    rid, name, desc = obj["repo_id"], obj["repo_name"], obj["repo_desc"]
    return {
        "id": rid, "name": name, "desc": desc, "version": 1, "last-modify": obj["ctime"],
        "size": count * 69, "file-count": count, "last-modifier": p.OWNER,
        "head-cmmt-id": obj["commit_id"], "root": obj["root_id"], "status": 0, "repo-type": None,
        "repo-id": rid, "repo-name": name, "repo-desc": desc, "last-modified": obj["ctime"],
        "encrypted": "enc_version" in obj, "magic": obj.get("magic", ""), "enc-version": obj.get("enc_version", 0),
        "random-key": obj.get("key"), "salt": obj.get("salt"), "pwd-hash": obj.get("pwd_hash", ""),
        "pwd-hash-algo": obj.get("pwd_hash_algo"), "pwd-hash-params": obj.get("pwd_hash_params"),
        "worktree": None, "relay-id": None, "last-sync-time": 0, "auto-sync": False, "worktree-invalid": False,
        "is-virtual": False, "origin-repo-id": None, "origin-repo-name": None, "origin-path": None,
        "is-original-owner": False, "virtual-perm": None, "store-id": rid, "is-corrupted": False,
        "repaired": False, "share-type": None, "permission": None, "user": None, "group-id": 0,
        "group-name": None, "is-shared": False,
    }


def decoded(raw):
    if "err_code" in raw:
        return {"error": raw["err_msg"]}
    if isinstance(raw["ret"], dict):
        return {"ret": {k.replace("-", "_"): v for k, v in raw["ret"].items()}}
    return raw


def response(item, call, state, writes, windows):
    """返回原文期望及跨副本期望。只替换已经与提交、缓存或输入相互核实的字段。"""
    kind, alias = item.get("kind"), item.get("alias")
    symbols = state.symbols
    if not kind:
        return cc.substitute(item["raw"], symbols), item["raw"]
    actual = json.loads(call["text"])["ret"]
    require(isinstance(actual, dict), f"{item['name']} 读回对象为空")
    if kind == "material":
        for key, field, size in (("magic", "magic", 64), ("wrapped", "random-key", 96), ("salt", "salt", 64)):
            symbols[key] = model.hex_field(actual.get(field), size)
        value = {"repo-id": "$explicit", "passwd": "$old", "enc-version": 3, "magic": "$magic",
                 "random-key": "$wrapped", "salt": "$salt", "pwd-hash": None, "pwd-hash-algo": None,
                 "pwd-hash-params": None}
        return {"ret": cc.substitute(value, symbols)}, {"ret": value}
    if kind == "key":
        value = {k: model.hex_field(actual.get(k), n) for k, n in (("key", 64), ("iv", 32))}
        require(state.keys.setdefault(alias, value) == value, "改密、升级、重启或接管改变数据密钥")
        require(len({x["key"] for x in state.keys.values()}) == len(state.keys), "不同库的数据密钥重复")
        return {"ret": value}, {"ret": {"key": "$key", "iv": "$iv"}}
    if kind == "event":
        update = writes[-1]
        stamp = sql.in_window(actual["ctime"], windows[-1])
        require(update["repo"] == symbols[alias] and update["event_ctime"] is None
                and update["ctime"] <= stamp <= call["window"][0], "事件和上次提交不匹配")
        update["event_ctime"] = stamp
        message = {"msg_type": "repo-update", "repo_id": update["repo"], "commit_id": update["head"]}
        return {"ret": {"content": json.dumps(message), "ctime": stamp}}, {"ret": {"content": "$update", "ctime": "$time"}}
    require(kind == "view", "未知验证类型")
    expected = repo_fields(state.commits[alias], state.views[alias]["count"])
    stable = expected.copy()
    for field in ("id", "repo-id", "store-id", "last-modify", "last-modified", "head-cmmt-id", "root",
                  "random-key", "magic", "pwd-hash", "salt"):
        if stable[field] not in (None, ""):
            stable[field] = "$" + field
    return {"ret": expected}, {"ret": stable}


def record(api, phase, item, request, call, expected, stable):
    name = phase + "-" + item["name"]
    require(call["request"] == api.digest(request), f"{name} 实际请求不符")
    require(call["text"] == first.compact(expected), f"{name} 响应原文不符")
    require(api.canonical(call["typed"]) == api.canonical(decoded(expected)), f"{name} 原客户端解码不符")
    return {"name": name, "phase": phase, "method": request[0], "frozen": False,
            "request": api.digest(item["request"]), "raw": hashlib.sha256(first.compact(stable).encode()).hexdigest(),
            "decoded": api.digest(decoded(stable)), "error": expected.get("err_code")}


def batches(items):
    waiting = []
    for item in items:
        # 拒绝和空操作也按单次写入观察，尤其是无法在同一探针内读取业务行的 MySQL。
        if item["request"][0] in p.WRITES:
            if waiting:
                yield waiting
                waiting = []
            yield [item]
        else:
            waiting.append(item)
    if waiting:
        yield waiting


def execute(api, server, db, phase, state, items, cases):
    before, frames, writes, windows = deepcopy(state.views), [], [], []
    require(fx.poll(server, db) == state.rows, f"{phase} 启动后业务行不符")
    for script in ("repo_trash_probe.py", "virtual_merge_probe.py"):
        api.docker("cp", HERE / script, f"{server.container_id}:/tmp/{script}")
    payload = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
    payload.update(client_sha256=fx.CLIENT_SHA256, sample=fx.PAYLOAD, files=state.files)
    for batch in batches(items):
        requests = [cc.substitute(item["request"], state.symbols) for item in batch]
        write = "write" in batch[0]
        if requests[0][0] == p.POST:
            api.docker("cp", fx.SAMPLE, f"{server.container_id}:{base.v1.INPUT}")
        payload.update(queries={} if db or write else first.sqlite_queries(), batch=[{"request": r} for r in requests])
        result = server.run(PROBE, payload)
        if write:
            item, call = batch[0], result["calls"][0]
            previous = deepcopy(state.rows)
            rows = fx.poll(server, db)
            writes.append(state.write(item, call, rows, result["added"]))
            windows.append(call["window"])
            fx.settled(server, db, previous, state.rows, rows, item["name"])
        else:
            require(not result["added"], f"{phase} 读操作、失败或空操作产生了额外对象")
            if db:
                require(first.mysql_rows(db) == state.rows, f"{phase} 读操作、失败或空操作改动业务行")
        for item, req, call in zip(batch, requests, result["calls"], strict=True):
            expected, stable = response(item, call, state, writes, windows)
            cases.append(record(api, phase, item, req, call, expected, stable))
            frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(), api.digest(call["typed"])])
            if call["rows"] is not None:
                require(call["rows"] == state.rows, f"{item['name']} 读操作、失败或空操作改动业务行")
    require(all((w["parent"] is None) == (w["event_ctime"] is None) for w in writes), "更新事件数量不符")
    block = {**state.block, **state.keys["legacy"]}
    require(server.run(PROBE, {"block": block}) == fx.PAYLOAD, "原有加密块未能从本进程缓存解出冻结样本")
    return {"before": before, "writes": writes, "frames_sha256": api.digest(frames)}


def prepare(api, backend, tmp, programs, items, sql_dir):
    root, start = tmp / "source", tmp / "v2"
    root.mkdir()
    start.mkdir()
    if backend == "mysql" and sql_dir is None:
        sql_dir = fx.mysql_scripts(api, tmp)
    snapshot, info = share.data.prepare(api, backend, start, "granted", sql_dir)
    info.update(cases=[], v2_manifest=share.data.MANIFEST, payload_sha256=fx.PAYLOAD)
    with cc.sandbox(api, snapshot) as db:
        if db:
            db.restore(snapshot)
            info["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == info["mysql_image"],
                    "造数 MySQL 镜像不符")
        state = model.State(api, start, db)
        with api.CServer(start, db) as server:
            info["process"] = fx.identify(api, server, db, programs, True)
            info.update(execute(api, server, db, "c_setup", state, items, info["cases"]))
            server.stop_and_export(root)
        state.export(api, root, db)
        model.seed_tokens(root, db, state)
        info.update(state.export(api, root, db))
        snapshot = db.snapshot() if db else None
        info["database_sha256"] = hashlib.sha256(snapshot).hexdigest() if db else share.database(api, root, db)
        return SimpleNamespace(root=root, snapshot=snapshot, info=info, state=state)


def run_copy(api, seed, profile, programs, factory):
    with TemporaryDirectory(prefix="encrypted-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            db.restore(seed.snapshot)
            report["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(report["mysql_uuid"] != seed.info["mysql_uuid"]
                    and api.docker("inspect", "--format", "{{.Image}}", db.container_id) == seed.info["mysql_image"],
                    "MySQL 实例与造数重复或镜像不符")
        state = deepcopy(seed.state)
        state.export(api, current, db)
        report["input_sha256"] = api.digest([share.database(api, current, db), seed.info["storage"]])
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
        return report, state.random


def compare(api, backend, seed, profile, copies):
    order = [(phase, phase + "-" + item["name"], item["request"][0]) for phase in PHASES for item in profile[phase]]
    seen = set()
    for copy, random in copies:
        require(len(random) == 11 and not seen.intersection(random), "不同副本重复使用新库 ID 或随机材料")
        seen.update(random)
        phases = copy["phases"]
        require(tuple(phases) == PHASES and len(copy["processes"]) == len(PHASES)
                and [(c["phase"], c["name"], c["method"]) for c in copy["cases"]] == order, "调用、阶段或进程不完整")
        before = seed.info["views"]
        for phase, details in phases.items():
            require(details["before"] == before and details["views"].keys() == p.VERSIONS.keys(), "缺少库状态或接管不连续")
            require(details["tokens"] == {"legacy": 0, "peer": 0, "control": 1}, "令牌清理范围不符")
            before = details["views"]
        for first_phase, second in (PHASES[:2], PHASES[2:]):
            fields = ("views", "rows_sha256", "counters_sha256", "other_sha256", "storage")
            require(all(phases[first_phase][key] == phases[second][key] for key in fields), "重启改变了业务状态")
    return cc.compare(api, [report for report, _ in copies], {"backend": backend, "container": seed.info["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    require(replay.file_sha256(fx.SAMPLE) == fx.PAYLOAD, "v6 样本摘要不符")
    profile, programs = plan(), {}
    with TemporaryDirectory(prefix="encrypted-source-") as tmp:
        seed = prepare(replay, backend, Path(tmp), programs, profile["c_setup"], sql_dir)
        copies = [run_copy(replay, seed, profile, programs, None) for _ in range(2)]
        digest = compare(replay, backend, seed, profile, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, profile, programs, candidate))
            compare(replay, backend, seed, profile, copies)
        cases = copies[0][0]["cases"]
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": seed.info, "calls": len(cases), "cases": cases, "sha256": digest,
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy, _ in copies]}
