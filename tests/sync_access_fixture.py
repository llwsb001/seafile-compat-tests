"""双 C 自比及可选候选对照，覆盖同步权限、配额、提交读取、重启与原版接管。"""

import argparse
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
plans = SimpleNamespace(**runpy.run_path(str(HERE / "sync_access_plan.py")))
rows = SimpleNamespace(**runpy.run_path(str(HERE / "sync_access_rows.py")))
plan, base, PHASES = plans.plan, plans.base, plans.PHASES
web, cc, share, data, require = base.web, base.cc, base.share, base.data, base.require
# 每份副本的五组、每组三次停服结果，含行、模式、自增主键和对象摘要。
STOPPED = {
    "sqlite": "25d921955789f9314167b91786d4246c0fb5e3c1ad11b811f0dadc2741399fa7",
    "mysql": "f40c10788601e0593b763ea35582bebcfd2e9c9902c78ea73840b7501856f8b8",
}


def config(backend, name):
    suffix = {plans.CLOUD: "\n" + plans.CLOUD_CONFIG + "\n", plans.QUOTA: "[quota]\ndefault=1K\n"}
    return web.config(backend, "internal") + suffix.get(name, "")


def options(name):
    if name == plans.CLOUD:
        return {"config_append": plans.CLOUD_CONFIG}
    return {"web_profile": "sync-quota"} if name == plans.QUOTA else {}


def batches(steps):
    """写调用、可能登记设备的请求和冻结 SQL 检查后马上查行，下载请求与其事件不拆开。"""
    batch = []
    for i, step in enumerate(steps):
        batch.append(step)
        if step.get("rpc", [None])[0] == "pop_event":
            if i and "client_id" in steps[i - 1].get("http", {}).get("query", {}):
                yield batch
                batch = []
        elif "rpc" in step or ("inspect" in step and "client_id" not in step.get("http", {}).get("query", {})):
            yield batch
            batch = []
    if batch:
        yield batch


def execute(api, server, db, process, expected, phase, steps, state, result, relay, owners, *, read=None):
    cc.connect(api, server)
    scripts = ("ccnet_probe", "web_access_probe", "zip_tasks_archive", "zip_tasks_probe", "c_identity")
    if read:
        scripts += ("sync_access_probe", "sync_read_http")
    for script in scripts:
        source = (Path(api.__file__).parent if script == "c_identity" else HERE) / f"{script}.py"
        api.docker("cp", source, f"{server.container_id}:/tmp/{source.name}")
    for batch in batches(steps):
        masks = {s["capture"]: secrets.token_hex(40) for s in batch if "rpc" in s and "capture" in s}
        registration = result["http"].get("new-device")
        probe = "sync_read_probe.py" if read else "sync_access_probe.py"
        report = server.run(HERE / probe, {
            "registered_until": registration["window"][1] if registration else None,
            "pid": process["pid"], "config": expected, "steps": batch, "symbols": state.symbols,
            "views": state.views, "heads": state.heads, "owners": owners, "masks": masks, "previous": relay,
            "queries": {} if db else rows.sqlite_queries(),
            **(read or {}),
        })
        count = read["repo_count"] if read else 12
        require(report["client_sha256"] == web.CLIENT_SHA and report["repo_count"] == len(state.rows["Repo"]) == count,
                "客户端文件或实际业务库数量不符")
        process.update(binary=server.evidence["binary"], socket=server.evidence["socket"], port=8082,
                       repo_count=report["repo_count"])
        require(not masks.keys() & relay.keys() and masks.keys() == report["issued"].keys() == report["relay"].keys(),
                "批次签发别名重复或遗漏")
        for k, key in masks.items():
            # 签发值只在容器内解码。宿主内存中的一次性掩码与中继值都不进入报告。
            relay[k] = {"mask": key, "encoded": report["relay"][k], "sha256": report["issued"][k]}
        result["issued"].update(report["issued"])
        require(not result["http"].keys() & report["http"].keys(), "HTTP 记录重复")
        result["http"].update(report["http"])
        if read:
            require(not result["polls"].keys() & report["polls"].keys(), "事件轮询记录重复")
            result["polls"].update(report["polls"])
        observed = rows.fingerprint_rows(rows.sql.first.mysql_rows(db)) if db else report["rows"]
        rows.normalize(observed, result["issued"])
        state.check(api, batch, report["cases"], observed, report["http"])
        result["cases"].extend({**case, "phase": phase} for case in report["cases"])


def run_profile(api, backend, root, db, uuid, source, factory, programs, name, spec, *, read=None):
    with TemporaryDirectory(prefix="sync-access-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        storage = data.storage(api, current)
        initial = api.digest([share.database(api, current, db), storage])
        key = "input_sha256" if read else "v2_sha256"
        require(source.setdefault(key, initial) == initial and storage == source["storage"],
                "未恢复相同停写输入")
        seed = cc.substitute(spec.get("seed", []), spec["symbols"])
        if db:
            for stmt in seed:
                stmt["sql"] = stmt["sql"].replace("INSERT OR REPLACE INTO", "REPLACE INTO")
        cc.seed_rows(current, db, {"seed": seed})
        state = rows.State(api, current, db, spec["symbols"])
        digest = share.database(api, current, db)
        result = {"input_sha256": api.digest([digest, storage]), "database_sha256": digest,
                  "storage_sha256": storage["sha256"], "processes": [], "cases": [], "issued": {},
                  "http": {}, "polls": {}, "mysql_uuid": uuid, "stopped": {}}
        expected, relay = config(backend, name), {}
        owners = {s["capture"]: state.symbols[s["rpc"][2][1:]] for phase in PHASES for s in spec[phase]
                  if s.get("rpc", [None])[0] == plans.ISSUE}
        for phase in PHASES:
            make = None if phase == "after_c_handoff" else factory
            after = Path(tmp) / phase
            after.mkdir()
            instance = (make or api.CServer)(current, db, **options(name))
            if read and read["notification"]:
                # 固定为隔离网络内无监听的回环地址。此场景只核对通知签发。
                instance.web_env.update(ENABLE_NOTIFICATION_SERVER="true",
                                        INNER_NOTIFICATION_SERVER_URL="http://127.0.0.1:1")
            with instance as server:
                process = web.identify(api, server, backend, db, make is None, programs, expected)
                result["processes"].append(process)
                execute(api, server, db, process, expected, phase, spec[phase], state, result, relay, owners, read=read)
                server.stop_and_export(after)
            result["stopped"][phase] = state.export(api, after, db, result["issued"], storage)
            current = after
        return result


def check_trace(api, spec, run, *, normalized=False):
    order = [(phase, step) for phase in PHASES for step in spec[phase]]
    require(len(order) == len(run["cases"]) and tuple(run["stopped"]) == PHASES
            and len(run["processes"]) == len(PHASES), "步骤、阶段或进程不完整")
    http, issued = set(), set()
    for (phase, step), case in zip(order, run["cases"], strict=True):
        name = step["name"]
        require((case["phase"], case["name"], case["frozen"]) == (phase, name, "history" in step)
                and case["raw"] and ("historical_match" in case) == case["frozen"], "步骤或冻结响应不符")
        if "http" in step:
            http.add(name)
            record = run["http"][name]
            wire = record["normalized_sha256"] if normalized else record["wire_sha256"]
            require(case["method"] == step["http"]["method"] and case["request"] == api.digest(step["http"])
                    and case["raw"] == wire and record["wire_sha256"] and record["request_sha256"]
                    and case["size"] >= 0 and case["body_sha256"], f"{name} HTTP 记录缺失")
        else:
            request = step["rpc"]
            require(case["method"] == request[0] and case["request"] == api.digest(request)
                    and case["decoded"] and case["error"] is None, f"{name} 原文或客户端解码不符")
            if request[0] == plans.ISSUE:
                issued.add(step["capture"])
                require(case["alias"] == step["capture"] and case["result"] == "issued", "签发记录不完整")
    require(http == run["http"].keys() and issued == run["issued"].keys(), "HTTP 或签发记录多余或缺失")
    if "update-device" in http:
        first, second = (run["http"][name] for name in ("new-device", "update-device"))
        require(first["window"][1] < second["window"][0] and first["sync_time"] < second["sync_time"],
                "设备两次登记的窗口重叠或同步时间未递增")


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "锁定版本或数据库后端不符")
    profiles = plan()
    programs, seen, containers = {}, set(), set()
    runs = {name: [] for name in profiles}
    with TemporaryDirectory(prefix="sync-access-source-") as tmp:
        root = Path(tmp) / "input"
        root.mkdir()
        if backend == "mysql" and sql_dir is None:
            sql_dir = base.objects.mysql_scripts(api, Path(tmp))
        snapshot, source = data.prepare(api, backend, root, "granted", sql_dir)
        source.update(v2_manifest=data.MANIFEST, v7_manifest=base.MANIFEST, storage=data.storage(api, root),
                      v7={k: list(v[1:]) for k, v in plans.FILES.items()})
        for factory in [None, None] + ([candidate] if candidate is not None else []):
            with cc.sandbox(api, snapshot) as db:
                for name, spec in profiles.items():
                    uuid = base.restore(api, db, snapshot, source)
                    try:
                        value = run_profile(api, backend, root, db, uuid, source, factory, programs, name, spec)
                    except subprocess.CalledProcessError:
                        raise ValueError(f"{backend} 第 {len(runs[name]) + 1} 份 {name} 回放失败") from None
                    check_trace(api, spec, value)
                    for process in value["processes"]:
                        require(process["container"] not in containers, "不同服务复用容器")
                        containers.add(process["container"])
                    for digest in value["issued"].values():
                        require(digest not in seen, "不同签发结果相同")
                        seen.add(digest)
                    copies = runs[name]
                    copies.append(value)
                    cc.compare(api, copies, {"backend": backend, "container": None})
                stopped = {name: copies[-1]["stopped"] for name, copies in runs.items()}
                require(api.digest(stopped) == STOPPED[backend], "停服后的行、模式、主键或对象与同端原版不符")
        return summary(api, backend, candidate, programs, source, runs)


def summary(api, backend, candidate, programs, source, runs):
    results = {}
    for name, copies in runs.items():
        cases, text = copies[0]["cases"], config(backend, name)
        results[name] = {
            "sha256": api.digest(cases), "cases": cases, "calls": len(cases), "config": text,
            "config_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "historical_differences": [c["name"] for c in cases if c.get("historical_match") is False],
            "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies],
        }
    return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": share.REVISION,
            "client": share.CLIENT, "client_sha256": web.CLIENT_SHA, "programs": programs,
            "source": source, "profiles": results,
            "sha256": api.digest({k: v["sha256"] for k, v in results.items()}),
            "calls": sum(v["calls"] for v in results.values())}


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
        sys.exit(f"同步访问双 C 自比未通过，{exc}")
