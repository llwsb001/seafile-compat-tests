"""从目录分享 v6 的同端原版停服快照自比两份 C，再允许独立候选执行和交回 C。"""

import hashlib
import json
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "directory_shares_rows.py")))
rpc = SimpleNamespace(**runpy.run_path(str(HERE / "read_rpc_matrix.py")))
plan, fx, sql, require = model.plan, model.fx, model.sql, model.require
cc, share, PHASES = fx.cc, fx.share, fx.PHASES


def probe(api, server, db, item, symbols):
    # 共享探针已把个人授权的 SQLite 采样放在 RPC 返回后。嵌套建库和组首次分享
    # 同样调度统计，不能在原版客户端刚收到响应时就持有 SQLite 读锁。
    if db is not None or not item.get("capture") or item["request"][0] == plan.USER:
        return fx.probe(api, server, db, item, symbols)

    def sample(script, payload):
        require(payload["queries"] and not item.get("inspect"), "预期只有新建视图和全表采样")
        call, = server.run(script, {**payload, "queries": {}})
        call["rows"] = fx.poll(server, None)
        return [call]

    # 仍使用相同的原文、解码、请求摘要和 UUID 校验。下次 RPC 前完成整表与统计收敛检查。
    return fx.probe(api, SimpleNamespace(evidence=server.evidence, run=sample), db, item, symbols)


def record(api, phase, item, call, state):
    if permission := item.get("lookup"):
        view = state.views["virtual"]
        repo, origin = view["repo"], view["origin"]
        personal = item["request"][0] == plan.PATH_USER
        fields = {"id": repo, "repo-id": repo, "head-cmmt-id": view["head"], "store-id": origin,
                  "origin-repo-id": origin, "origin-repo-name": "v6 share source", "origin-path": "/team",
                  "name": "team", "repo-name": "team", "is-virtual": True, "permission": permission,
                  "user": share.OWNER, "group-id": 0 if personal else 2, "share-type": "personal" if personal else "group",
                  "last-modify": view["ctime"], "last-modified": view["ctime"], "last-modifier": share.OWNER}
        mask = ("id", "repo-id", "head-cmmt-id", "store-id", "origin-repo-id", "last-modify", "last-modified")
        typed = rpc.expected_decoded(item["request"][0], json.loads(call["text"]))
        require(api.canonical(typed) == api.canonical(call["typed"]), f"{item['name']} 原客户端解码不符")
        cases = []
        fx.first.record(api, cases, item["name"], {**call, "request": item["request"]}, fields, mask)
        case, = cases
        case.update(phase=phase, frozen=False)
    else:
        case = fx.response(api, phase, item, state.symbols, call)
        case["request"] = api.digest(item["request"])
    case["rows"] = state.stable(api)
    return case


def check_db(api, db, source):
    if db is not None:
        require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == source["mysql_image"],
                "MySQL 镜像与造数环境不符")


def run_copy(api, seed, profile, source, programs, factory):
    with TemporaryDirectory(prefix="directory-shares-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db is not None:
            check_db(api, db, source)
            db.restore(seed.snapshot)
            report["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "复用造数 MySQL")
        state = model.State(api, seed, profile["symbols"])
        initial = (state.rows, seed.other, state.counters)
        require(sql.stopped(api, current, db) == initial and share.data.storage(api, current) == seed.info["storage"],
                "起始业务数据、模式、主键或存储不符")
        report["input_sha256"] = api.digest([*initial, seed.info["storage"]])
        model.faults(current, db)
        before, schema, keys = sql.stopped(api, current, db)
        require(before == state.rows and keys == state.counters and schema != seed.other, "拒写触发器安装不符")
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            frames = []
            with make(current, db, config_append="") as server:
                report["processes"].append(fx.identify(api, server, db, programs, original))
                require(fx.poll(server, db) == state.rows, f"{phase} 启动后业务数据变化")
                for item in profile[phase]:
                    request, call = probe(api, server, db, item, state.symbols)
                    frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                                   api.digest(call["typed"])])
                    state.apply(server, db, request, item, call)
                    report["cases"].append(record(api, phase, item, call, state))
                server.stop_and_export(after)
            report["phases"][phase] = state.export(api, after, db, schema, frames)
            if phase == "steps":
                model.faults(after, db, remove=True)
                schema = seed.other
                require(sql.stopped(api, after, db) == (state.rows, schema, state.counters),
                        "卸载拒写条件后表、模式或自增号不符")
            current = after
        return report


def compare(api, backend, seed, profile, copies):
    expected = [(p, x["name"], x["request"][0], x["frozen"]) for p in PHASES for x in profile[p]]
    for copy in copies:
        actual = [(x["phase"], x["name"], x["method"], x["frozen"]) for x in copy["cases"]]
        require(expected == actual and tuple(copy["phases"]) == PHASES and len(copy["processes"]) == len(PHASES),
                "目录分享步骤、进程或阶段不完整")
        steps, restart, handoff, verify = copy["phases"].values()
        require(set(steps["views"]) == {"virtual", "nested", "failed", "zero"}
                and steps["views"] == restart["views"] and steps["storage"] == restart["storage"]
                and handoff["views"].keys() == steps["views"].keys() | {"sibling"}
                and all(handoff["views"][key] == view for key, view in steps["views"].items())
                and all(handoff[k] == verify[k] for k in handoff if k != "frames_sha256"),
                "重启与接管后的映射、数据或对象不符")
    return cc.compare(api, copies, {"backend": backend, "container": seed.info["processes"][0]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    profile, programs = plan.plan_for(backend), {}
    with TemporaryDirectory(prefix="directory-shares-seed-") as tmp:
        root = Path(tmp)
        base = root / "v2"
        base.mkdir()
        if backend == "mysql" and sql_dir is None:
            sql_dir = fx.mysql_scripts(replay, root)
        snapshot, source = share.data.prepare(replay, backend, base, "granted", sql_dir)
        source.update(storage=share.data.storage(replay, base), v2_manifest=share.data.MANIFEST, v6=plan.V6)
        with cc.sandbox(replay, snapshot) as db:
            check_db(replay, db, source)
            seed = fx.prepare(replay, base, snapshot, db, profile, programs, root / "seed")
            seed.roots = model.seed_roots(seed, profile["symbols"])
            seed.info["counters_sha256"] = replay.digest(seed.counters)
        copies = [run_copy(replay, seed, profile, source, programs, None) for _ in range(2)]
        digest = compare(replay, backend, seed, profile, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, profile, source, programs, candidate))
            compare(replay, backend, seed, profile, copies)
        cases = copies[0]["cases"]
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": source, "setup": seed.info, "cases": cases, "calls": len(cases),
                "writes": sum(c["method"] in plan.WRITES for c in cases), "sha256": digest,
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
