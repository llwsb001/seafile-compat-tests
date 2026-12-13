"""在两份同端锁定原版和可选候选上回放同步上传、快进、合并及原版接管。"""

import argparse
from contextlib import nullcontext
import hashlib
from pathlib import Path
import runpy
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
state = SimpleNamespace(**runpy.run_path(str(HERE / "sync_write_state.py")))
access = SimpleNamespace(**runpy.run_path(str(HERE / "sync_access_fixture.py")))
plans, form, require = state.plans, state.form, state.require
base, cc, PHASES = plans.base, plans.cc, plans.PHASES
data, web, share = base.data, base.web, base.share


def config(backend, name):
    extra = "verify_client_blocks_after_sync=true\n" if name == plans.TRANSFER else ""
    return web.config(backend, "internal") + extra


def connect(api, server):
    form.connect(api, server)
    for script in ("multipart_probe", "sync_access_probe", "sync_read_probe", "sync_read_http",
                   "sync_write_http", "sync_write_objects", "verify_fixtures"):
        api.docker("cp", HERE / f"{script}.py", f"{server.container_id}:/tmp/{script}.py")


def replay_batch(api, server, db, proc, batch, view, relay, result):
    masks = {s["capture"]: secrets.token_hex(40) for s in batch if s.get("rpc", [None])[0] == plans.ISSUE}
    report = server.run(HERE / "sync_write_probe.py", {
        "pid": proc["pid"], "config": server.evidence["config"], "steps": batch, "symbols": view.s,
        "previous": relay, "masks": masks, "head": view.head, "merge_window": view.window,
        "queries": {} if db else view.sync.sqlite_queries(),
    })
    require(report["client_sha256"] == web.CLIENT_SHA and report["repo_count"] == len(view.rows["Repo"]) == 12
            and report["port"] == 8082, "原客户端、业务库或端口不符")
    proc.update(binary=server.evidence["binary"], socket=server.evidence["socket"], port=report["port"],
                repo_count=report["repo_count"])
    require(not relay.keys() & masks.keys() and masks.keys() == report["issued"].keys() == report["relay"].keys(),
            "签发或中继缺失、重复")
    for alias, mask in masks.items():
        relay[alias] = {"mask": mask, "encoded": report["relay"][alias], "sha256": report["issued"][alias]}
    for key in ("issued", "http", "events", "polls"):
        require(not result[key].keys() & report[key].keys(), f"{key} 批次重复")
        result[key].update(report[key])
    view.apply(api, server, db, batch, report, result)
    return report["cases"]


def run_copy(api, backend, seed, factory, programs, name, spec, observe=None, hub=None):
    with TemporaryDirectory(prefix="sync-write-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        uuid = base.restore(api, db, seed.snapshot, seed.source)
        storage, database = data.storage(api, current), share.database(api, current, db)
        require(storage == seed.source["storage"] and database == seed.source["database_sha256"]
                and (db is None or uuid != seed.source["mysql_uuid"]), "未独立恢复相同输入")
        view = state.State(api, current, db, spec["symbols"])
        result = {"input_sha256": api.digest([database, storage]), "mysql_uuid": uuid, "processes": [], "cases": [],
                  "issued": {}, "http": {}, "writes": {}, "events": {}, "polls": {}, "stat_polls": {},
                  "disk": {}, "stopped": {}}
        relay = {}
        options = {"web_profile": "sync-write"} if name == plans.TRANSFER else {}
        for phase in PHASES:
            make = None if phase == "after_c_handoff" else factory
            after = Path(tmp) / phase
            after.mkdir()
            # 只有合并所在的首启需要 Seahub。重启和原版接管不应再次生成冲突名。
            live = hub is not None and phase == "steps"
            settings = {"web_profile": "hub-root"} if live else options
            instance = (make or api.CServer)(current, db, **settings)
            capture = observe(api, instance, name, phase) if observe else None
            with instance as server:
                proc = web.identify(api, server, backend, db, make is None, programs, config(backend, name))
                result["processes"].append(proc)
                connect(api, server)
                if capture:
                    capture.start()
                with hub.Capture(api, server, backend) if live else nullcontext() as session:
                    for batch in plans.batches(spec[phase]):
                        try:
                            cases = replay_batch(api, server, db, proc, batch, view, relay, result)
                        except subprocess.CalledProcessError:
                            raise ValueError(f"{batch[-1]['name']} 所在批次容器回放失败") from None
                        except (ValueError, TimeoutError) as exc:
                            raise type(exc)(f"{batch[-1]['name']} 所在批次未通过，{exc}") from exc
                        result["cases"].extend({**case, "phase": phase} for case in cases)
                if live:
                    proc["seahub"] = session.result
                if capture:
                    result.setdefault("notifications", {})[phase] = capture.sync(view.repo, result)
                server.stop_and_export(after)
            result["stopped"][phase] = view.export(api, after, db, result["issued"])
            current = after
        return result


def check_trace(api, spec, run):
    access.check_trace(api, spec, run, normalized=True)
    http = run["http"]
    require(run["events"].keys() == http.keys() and run["polls"].keys() <= http.keys(),
            "分支更新和传输事件记录不完整")
    checkpoints = {batch[-1]["name"] for phase in PHASES for batch in plans.batches(spec[phase])}
    require(run["disk"].keys() == run["stat_polls"].keys() == checkpoints
            == {c["name"] for c in run["cases"] if "checkpoint" in c}, "批末对象或业务行证据不完整")
    require(run["writes"].keys() == {s["name"] for p in PHASES for s in spec[p] if "publish" in s}
            and len(run["writes"]) == 2, "快进或合并提交缺失")
    for phase in PHASES:
        last = spec[phase][-1]["name"]
        stopped = run["stopped"][phase]
        final = next(c for c in run["cases"] if c["name"] == last)
        require(run["disk"][last] == stopped["disk_sha256"]
                and all(stopped[k] == v for k, v in final["checkpoint"].items()), "停服快照与末次批检不一致")
    require(run["stopped"]["after_restart"] == run["stopped"]["after_c_handoff"],
            "原版接管读回改变业务行或对象")


def run(api, backend, candidate=None, *, sql_dir=None, observe=None, hub=None):
    require(api.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "原版或数据库后端不符")
    profiles = plans.plan() if hub is None else {plans.CONFLICT: plans.plan(nickname=hub.NICKNAME)[plans.CONFLICT]}
    programs, containers, databases, issued = {}, set(), set(), set()
    runs = {name: [] for name in profiles}
    with TemporaryDirectory(prefix="sync-write-") as tmp:
        root = Path(tmp)
        if backend == "mysql" and sql_dir is None:
            sql_dir = base.objects.mysql_scripts(api, root)
        snapshot, source = data.prepare(api, backend, root, "granted", sql_dir)
        with cc.sandbox(api, snapshot) as db:
            uuid = base.restore(api, db, snapshot, source)
            if db:
                databases.add(uuid)
            storage, database = data.storage(api, root), share.database(api, root, db)
        source.update(storage=storage, database_sha256=database, input_sha256=api.digest([database, storage]),
                      mysql_uuid=uuid, v2_manifest=data.MANIFEST, v7_manifest=base.MANIFEST,
                      v7_requests=plans.REQUESTS, v7_history=plans.HISTORY)
        seed = SimpleNamespace(root=root, snapshot=snapshot, source=source)
        for factory in [None, None] + ([candidate] if candidate is not None else []):
            for name, spec in profiles.items():
                copies = runs[name]
                index = len(copies) + 1
                try:
                    result = run_copy(api, backend, seed, factory, programs, name, spec, observe, hub)
                    check_trace(api, spec, result)
                    copies.append(result)
                    cc.compare(api, copies, {"backend": backend, "container": None})
                except (ValueError, TimeoutError) as exc:
                    raise type(exc)(f"{backend} {name} 第 {index} 份，{exc}") from exc
                for proc in result["processes"]:
                    require(proc["container"] not in containers, "服务容器重复")
                    containers.add(proc["container"])
                for sha in result["issued"].values():
                    require(sha not in issued, "签发值重复")
                    issued.add(sha)
                if backend == "mysql":
                    require(result["mysql_uuid"] not in databases, "数据库实例重复")
                    databases.add(result["mysql_uuid"])
        report = access.summary(api, backend, candidate, programs, source, runs)
        for name, row in report["profiles"].items():
            row["config"] = config(backend, name)
            row["config_sha256"] = hashlib.sha256(row["config"].encode()).hexdigest()
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rust-root", required=True, type=Path)
    parser.add_argument("--backend", choices=("sqlite", "mysql", "both"), default="both")
    options = parser.parse_args()
    sys.path.insert(0, str(options.rust_root.resolve() / "ci/baseline"))
    import replay
    backends = ("sqlite", "mysql") if options.backend == "both" else (options.backend,)
    print(replay.canonical({key: run(replay, key) for key in backends}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"同步写入自比未通过，{exc}")
