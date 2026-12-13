"""普通表单上传与更新双 C 自比，按同一份建库快照对照候选、重启和原版续写。"""

import argparse
from pathlib import Path
import runpy
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
plans = SimpleNamespace(**runpy.run_path(str(HERE / "multipart_plan.py")))
rows = SimpleNamespace(**runpy.run_path(str(HERE / "multipart_state.py")))
base, PHASES, cc, require = plans.base, plans.PHASES, plans.cc, plans.require
web, share, data = base.web, base.share, base.data


def batches(steps):
    batch = []
    for step in steps:
        batch.append(step)
        if "writes" in step or "inspect" in step or step.get("rpc", [None])[0] == plans.SYNC:
            yield batch
            batch = []
    if batch:
        yield batch


def connect(api, server):
    cc.connect(api, server)
    for script in ("ccnet_probe", "web_access_probe", "zip_tasks_archive", "zip_tasks_probe",
                   "web_download_http", "multipart_http", "c_identity"):
        source = (Path(api.__file__).parent if script == "c_identity" else HERE) / f"{script}.py"
        api.docker("cp", source, f"{server.container_id}:/tmp/{source.name}")


def probe(server, process, batch, symbols, files, relay, *, setup=False, script=HERE / "multipart_probe.py"):
    masks = {s["capture"]: secrets.token_hex(40 if s["rpc"][0] == plans.SYNC else 36)
             for s in batch if s.get("rpc", [None])[0] in (plans.SYNC, plans.ISSUE)}
    evidence = server.evidence
    report = server.run(script, {
        "pid": process["pid"], "config": evidence["config"], "steps": batch, "symbols": symbols,
        "previous": relay, "masks": masks, "head": symbols.get("head"), "files": files,
        "queries": {} if setup or evidence["backend"] == "mysql" else rows.sync.sqlite_queries(),
    })
    require(report["client_sha256"] == web.CLIENT_SHA and report["repo_count"] == (12 if setup else 13)
            and report["port"] == 8082, "原客户端文件、库数量或 HTTP 监听不符")
    process.update(binary=evidence["binary"], socket=evidence["socket"], port=report["port"],
                   repo_count=report["repo_count"])
    require(not masks.keys() & relay.keys() and masks.keys() == report["issued"].keys() == report["relay"].keys(),
            "批次签发别名重复或遗漏")
    # 仅在本副本内中继，重启后也用原值检查过期。中继字段和正文均不写入报告。
    for alias, mask in masks.items():
        relay[alias] = {"mask": mask, "encoded": report["relay"][alias], "sha256": report["issued"][alias]}
    return report


def prepare(api, backend, tmp, programs, sql_dir, spec, *, scenario=None):
    initial, root = tmp / "v2", tmp / "source"
    initial.mkdir()
    root.mkdir()
    if backend == "mysql" and sql_dir is None:
        sql_dir = base.objects.mysql_scripts(api, tmp)
    snapshot, source = data.prepare(api, backend, initial, "granted", sql_dir)
    with cc.sandbox(api, snapshot) as db:
        source["mysql_uuid"] = base.restore(api, db, snapshot, source)
        storage = data.storage(api, initial)
        source["v2_sha256"] = api.digest([share.database(api, initial, db), storage])
        before = rows.sql.stopped(api, initial, db)
        with api.CServer(initial, db) as server:
            process = web.identify(api, server, backend, db, True, programs, web.config(backend, "internal"))
            connect(api, server)
            report = probe(server, process, spec["c_setup"], spec["symbols"], {}, {}, setup=True)
            server.stop_and_export(root)
        history, template = rows.setup(api, root, db, report, before, storage)
        case, = report["cases"]
        require(case["name"] == spec["c_setup"][0]["name"] and case["method"] == "seafile_create_repo"
                and case["historical_match"] and case["raw"] and case["decoded"], "原版造数回执异常")
        source.update(process=process, storage=data.storage(api, root), database_sha256=share.database(api, root, db),
                      v2_manifest=data.MANIFEST, v7_manifest=plans.MANIFEST,
                      case=case, repo=history.repo, head=history.head,
                      window=report["setup_window"], ctime=history.commits[0]["ctime"])
        source.update(scenario or {"v7_upload": plans.UPLOAD, "v7_history": plans.HISTORY})
        snapshot = db.snapshot() if db is not None else None
    return SimpleNamespace(root=root, source=source, snapshot=snapshot, template=template, history=history,
                           symbols={**spec["symbols"], "repo": history.repo, "head": history.head})


def run_copy(api, backend, seed, factory, programs, spec):
    with TemporaryDirectory(prefix="multipart-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        uuid = base.restore(api, db, seed.snapshot, seed.source)
        storage, database = data.storage(api, current), share.database(api, current, db)
        require(storage == seed.source["storage"] and database == seed.source["database_sha256"]
                and (db is None or uuid != seed.source["mysql_uuid"]), "未独立还原相同的原版建库快照")
        state = rows.State(api, current, db, seed)
        result = {"input_sha256": api.digest([database, storage]), "mysql_uuid": uuid, "processes": [], "cases": [],
                  "issued": {}, "http": {}, "writes": {}, "events": {}, "polls": {}, "stat_polls": {}, "stopped": {}}
        relay = {}
        for phase in PHASES:
            make = None if phase == "after_c_handoff" else factory
            after = Path(tmp) / phase
            after.mkdir()
            with (make or api.CServer)(current, db) as server:
                process = web.identify(api, server, backend, db, make is None, programs, web.config(backend, "internal"))
                result["processes"].append(process)
                connect(api, server)
                for batch in batches(spec[phase]):
                    report = probe(server, process, batch, state.symbols, state.files, relay)
                    for key in ("issued", "http", "events", "polls"):
                        require(not result[key].keys() & report[key].keys(), f"{key} 出现重复批次记录")
                        result[key].update(report[key])
                    state.apply(api, server, db, batch, report, result)
                    result["cases"].extend({**case, "phase": phase} for case in report["cases"])
                server.stop_and_export(after)
            result["stopped"][phase] = state.export(api, after, db, result["issued"])
            current = after
        return result


def check_calls(api, spec, result, count):
    order = [(phase, step) for phase in PHASES for step in spec[phase]]
    http, writes, issued = set(), set(), set()
    for (phase, step), case in zip(order, result["cases"], strict=True):
        name = step["name"]
        require((case["phase"], case["name"], case["frozen"]) == (phase, name, "history" in step)
                and case["raw"] and ("historical_match" in case) == case["frozen"], "步骤或冻结响应不符")
        if "http" in step:
            http.add(name)
            require(case["method"] == step["http"]["method"] and case["request"] == api.digest(step["http"])
                    and result["http"][name]["wire_sha256"] and result["http"][name]["request_sha256"],
                    f"{name} HTTP 证据不符")
            if step.get("writes"):
                writes.add(name)
        else:
            method = step["rpc"][0]
            require(case["method"] == method and case["request"] == api.digest(step["rpc"])
                    and case["decoded"] and case["error"] is None, f"{name} 原文或原版解码不符")
            if method in (plans.SYNC, plans.ISSUE):
                issued.add(step["capture"])
    require(len(order) == count and http == result["http"].keys() == result["events"].keys()
            and issued == result["issued"].keys() and writes == result["writes"].keys(),
            "HTTP、事件、签发或写入记录多余或缺失")


def check_trace(api, spec, result):
    check_calls(api, spec, result, 46)
    first, restart, handoff = (result["stopped"][phase] for phase in PHASES)
    require(first == restart and handoff["head"] != first["head"] and handoff["commits"] == first["commits"] + 1,
            "重启改变了停写快照或接管没有续写")


def run(api, backend, candidate=None, *, sql_dir=None):
    return compare_uploads(api, backend, candidate, sql_dir, plans.plan(), run_copy, check_trace)


def compare_uploads(api, backend, candidate, sql_dir, spec, execute, validate, *, scenario=None):
    require(api.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "原版或后端不符")
    programs, copies, seen = {}, [], set()
    with TemporaryDirectory(prefix="multipart-source-") as tmp:
        seed = prepare(api, backend, Path(tmp), programs, sql_dir, spec, scenario=scenario)
        for factory in [None, None] + ([candidate] if candidate is not None else []):
            try:
                result = execute(api, backend, seed, factory, programs, spec)
                validate(api, spec, result)
            except subprocess.CalledProcessError:
                raise ValueError(f"{backend} 第 {len(copies) + 1} 份上传回放失败") from None
            except (ValueError, TimeoutError) as exc:
                raise type(exc)(f"{backend} 第 {len(copies) + 1} 份上传回放失败，{exc}") from exc
            for digest in result["issued"].values():
                require(digest not in seen, "不同签发结果相同")
                seen.add(digest)
            copies.append(result)
            digest = cc.compare(api, copies, {"backend": backend, "container": seed.source["process"]["container"]})
        cases = copies[0]["cases"]
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": share.REVISION,
                "client": share.CLIENT, "client_sha256": web.CLIENT_SHA, "programs": programs,
                "source": seed.source, "calls": len(cases), "sha256": digest, "cases": cases,
                "historical_differences": [c["name"] for c in cases if c.get("historical_match") is False],
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}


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
        sys.exit(f"表单上传双 C 自比未通过，{exc}")
