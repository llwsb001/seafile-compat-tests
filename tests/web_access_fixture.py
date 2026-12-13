"""基于 v2 停写副本，用锁定原版重新裁决 v4 Web 访问请求。"""

import argparse
import hashlib
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID

HERE = Path(__file__).resolve().parent
share = SimpleNamespace(**runpy.run_path(str(HERE / "share_read_fixture.py")))
cc, data, require = share.cc, share.data, share.require
CLIENT_SHA = "a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52"
V4 = "ce39595237e6c77eff66ce24fc80ac68a351dff0da9574855da91c1c7c254fe5"
HISTORY = "b47103821eb3b2c30f52d2eef6334ad79f927854fa1dbf4c2b1fba4591d77102"
ISSUE = "seafile_web_get_access_token"
QUERY = "seafile_web_query_access_token"
PHASES = ("steps", "after_restart")
OVERRIDES = {"lifecycle": "false", "leading-zero-ttl": "false", "env-enabled": "true", "internal": None}


def profiles():
    manifest = cc.frozen("v4/manifest.json", V4)
    require(manifest["v2_manifest_sha256"] == data.MANIFEST and manifest["snapshot"] == "permissions",
            "v4 输入不属于 v2 权限样本")
    selected = cc.substitute(manifest["profiles"], manifest["symbols"])
    # 内置 HTTP 下 ZIP 会触发后台任务。本组只签发普通操作，分别验证非零和零的消费语义。
    steps = []
    for case in selected["lifecycle"]["steps"]:
        request = case["request"]
        if case.get("alias") in (None, "one"):
            continue
        if request[3].startswith(("download-dir", "download-multi")):
            continue
        op = request[3]
        once = 0 if op == "download" else -1 if op == "view" else 2
        steps.append({"name": "issue-" + op, "request": [*request[:-1], once], "alias": op})
        for prefix in ("first-", "again-"):
            steps.append({"name": prefix + op, "request": [QUERY, "@" + op]})
    concurrent = cc.substitute(manifest["concurrent_issue"], manifest["symbols"])
    steps += [
        {"name": "issue-concurrent", "request": concurrent, "alias": "concurrent"},
        {"name": "consume", "request": [QUERY, "@concurrent"], "concurrent": True},
        {"name": "after-concurrent", "request": [QUERY, "@concurrent"]},
    ]
    selected["internal"] = {"steps": steps}
    return selected


def config(backend, profile):
    external = profile in ("lifecycle", "leading-zero-ttl")
    ttl = "web_token_expire_time=03\n" if profile == "leading-zero-ttl" else ""
    return (f"[database]\ntype={backend}\ncreate_tables=false\n[fileserver]\nhost=127.0.0.1\nport=8082\n"
            f"use_go_fileserver={str(external).lower()}\n{ttl}")


def identify(api, server, backend, db, original, programs, expected):
    ev = server.evidence
    kind = "c" if original else "candidate"
    revision = ev.get("revision" if original else "client_revision")
    binary = "/opt/c/bin/seaf-server" if original else "/tmp/seaf/seaf-server"
    require((backend == "mysql") == (db is not None) and ev["backend"] == backend
            and ev["client"] == share.CLIENT and revision == share.REVISION
            and ev["socket"] == "/tmp/seaf/seafile-data/seafile.sock" and ev["container"] == server.container_id
            and ev["binary"] == binary and ev["config"] == expected, "服务、客户端或配置身份不符")
    require(programs.setdefault(kind, ev["sha256"]) == ev["sha256"]
            and (original or programs["c"] != ev["sha256"]), "服务产物变化或候选复用原版")
    require(programs.setdefault("image", ev["image"]) == ev["image"] ==
            api.docker("inspect", "--format", "{{.Image}}", server.container_id), "客户端镜像不符")
    network = "none" if db is None else "container:" + db.container_id
    require(api.docker("inspect", "--format", "{{.HostConfig.NetworkMode}}", server.container_id) == network,
            "网络与隔离数据库不符")
    return {k: ev[k] for k in ("container", "pid", "sha256")}


def run_profile(api, backend, root, db, name, spec, factory, programs, context):
    with TemporaryDirectory(prefix="web-access-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        storage = data.storage(api, current)
        before = share.database(api, current, db)
        result = {"input_sha256": api.digest([before, storage]), "database_sha256": before,
                  "storage_sha256": storage["sha256"], "processes": [], "cases": [], "issued": {}}
        if db is not None:
            result["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(str(UUID(result["mysql_uuid"])) == result["mysql_uuid"], "MySQL 实例 ID 不符")
        expected = config(backend, name)
        relay = Path(tmp) / "web-restart"
        for phase in PHASES:
            if phase not in spec:
                continue
            after = Path(tmp) / phase
            after.mkdir()
            profile = None if name == "internal" else name
            with (factory or api.CServer)(current, db, web_profile=profile) as server:
                process = identify(api, server, backend, db, factory is None, programs, expected)
                result["processes"].append(process)
                cc.connect(api, server)
                api.docker("cp", HERE / "ccnet_probe.py", f"{server.container_id}:/tmp/ccnet_probe.py")
                remote = f"{server.container_id}:/tmp/web-restart"
                previous = None
                if phase == "after_restart":
                    previous = result["issued"]["repeat"]
                    require(api.file_sha256(relay) == previous, "重启前的签发摘要不符")
                    api.docker("cp", relay, remote)
                save = phase == "steps" and "after_restart" in spec
                try:
                    report = server.run(HERE / "web_access_probe.py", {
                        "pid": process["pid"], "config": expected, "override": OVERRIDES[name],
                        "steps": spec[phase], "save_repeat": save, "previous": previous,
                    })
                except subprocess.SubprocessError:
                    # 容器探针另报失败步骤，不转述命令行、载荷或客户端异常。
                    raise ValueError(f"{context} {phase} 探针运行失败") from None
                require(report["client_sha256"] == CLIENT_SHA, "原版客户端文件不符")
                require(report.get("previous_sha256") == previous, "未使用原实例签发的令牌")
                result["cases"].extend({**case, "phase": phase} for case in report["cases"])
                require(not (result["issued"].keys() & report["issued"].keys()), "重复的令牌别名")
                result["issued"].update(report["issued"])
                for key in ("previous_sha256", "timing", "concurrent"):
                    if key in report:
                        result[key] = report[key]
                server.stop_and_export(after)
                if save:
                    api.docker("cp", remote, relay)
            require(data.storage(api, after) == storage, "Web 访问改变了存储对象")
            require(share.database(api, after, db) == before, "Web 访问改变了业务库")
            current = after
        return result


def historical_differences(api, name, cases):
    """旧版本仅作差异记录，原文按本次两个原版进程的实测字节比较。"""
    if name == "internal":
        return []
    old = cc.frozen("v4/expected.json", HISTORY)[name]
    require([c["name"] for c in cases] == [c["name"] for c in old], "v4 场景缺失或顺序不同")
    return [c["name"] for c, ref in zip(cases, old)
            if (c["json"], c["decoded"]) != (api.digest(ref["raw"]), api.digest(ref["python"]))]


def check_trace(api, spec, run):
    expected = []
    aliases = set()
    for phase in PHASES:
        for step in spec.get(phase, []):
            if alias := step.get("alias"):
                aliases.add(alias)
            names = ([f"{step['name']}-{i}" for i in range(1, 9)]
                     if step.get("concurrent") else [step["name"]])
            expected.extend((phase, name, step["request"][0], api.digest(step["request"]), step.get("alias"))
                            for name in names)
    actual = [(c["phase"], c["name"], c["method"], c["request"], c["alias"]) for c in run["cases"]]
    require(actual == expected and run["issued"].keys() == aliases, "回放请求、阶段或签发别名不符")


def check_observations(name, run, context=""):
    cases = {case["name"]: case for case in run["cases"]}
    if name == "lifecycle":
        require(run["previous_sha256"] == run["issued"]["repeat"]
                and cases["old-token-after-restart"]["result"] == "null"
                and cases["new-token-after-restart"]["result"] == "access"
                and cases["new-token-consumed"]["result"] == "null", "重启前后令牌消费不符")
    if name == "leading-zero-ttl":
        timing = run["timing"]
        require(0 <= timing["before_ns"] < 3_000_000_000 and
                timing["after_ns"] >= timing["wait_ns"] >= 3_200_000_000, "短有效期窗口不符")
    if name == "internal":
        concurrent = run["concurrent"]
        outcomes = sorted(concurrent["outcomes"])
        require((concurrent["connections"], concurrent["successes"], concurrent["empty"]) == (8, 1, 7)
                and outcomes == ["access"] + ["null"] * 7
                and outcomes == sorted(cases[f"consume-{i}"]["result"] for i in range(1, 9)),
                f"{context} steps consume 8 连接并发消费不符，成功 {outcomes.count('access')}，空 {outcomes.count('null')}")
        require(cases["after-concurrent"]["result"] == "null",
                f"{context} steps after-concurrent 并发消费后再次查询非空")
        for alias in run["issued"].keys() - {"concurrent"}:
            expected = "access" if alias == "download" else "null"
            require(cases["first-" + alias]["result"] == "access"
                    and cases["again-" + alias]["result"] == expected, "普通操作消费次数不符")


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == share.REVISION, "原版 C 版本不符")
    selected = profiles()
    programs, runs = {}, {name: [] for name in selected}
    seen = set()
    with TemporaryDirectory(prefix="web-seed-") as tmp:
        root = Path(tmp)
        snapshot, source = data.prepare(api, backend, root, "granted", sql_dir)
        factories = [None, None] if candidate is None else [None, None, candidate]
        for index, factory in enumerate(factories, 1):
            role = f"C{index}" if factory is None else "candidate"
            with cc.sandbox(api, snapshot) as db:
                if db is not None:
                    require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) ==
                            source["mysql_image"], "MySQL 镜像与建表实例不一致")
                for name, spec in selected.items():
                    if db is not None:
                        db.restore(snapshot)
                    context = f"{backend} {role} {name}"
                    observed = run_profile(api, backend, root, db, name, spec, factory, programs, context)
                    check_trace(api, spec, observed)
                    check_observations(name, observed, context)
                    for digest in observed["issued"].values():
                        require(digest not in seen, "跨场景或副本签发了重复的令牌")
                        seen.add(digest)
                    runs[name].append(observed)
                    if len(runs[name]) > 1:
                        cc.compare(api, runs[name], {"backend": backend, "container": None})
        reports = {}
        for name, copies in runs.items():
            cases = copies[0]["cases"]
            reports[name] = {
                "sha256": api.digest(cases), "cases": cases, "calls": len(cases),
                "config_sha256": hashlib.sha256(config(backend, name).encode()).hexdigest(),
                "historical_differences": historical_differences(api, name, cases),
                "instances": [{k: v for k, v in r.items() if k != "cases"} for r in copies],
            }
        return {"backend": backend, "candidate_checked": candidate is not None,
                "c_revision": share.REVISION, "client": share.CLIENT, "client_sha256": CLIENT_SHA,
                "source": source, "programs": programs, "profiles": reports, "storage": data.storage(api, root),
                "calls": sum(report["calls"] for report in reports.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rust-root", type=Path, required=True)
    parser.add_argument("--backend", choices=("sqlite", "mysql", "both"), default="both")
    options = parser.parse_args()
    sys.path.insert(0, str(options.rust_root.resolve() / "ci/baseline"))
    import replay
    from repo_trash_fixture import mysql_scripts

    backends = ("sqlite", "mysql") if options.backend == "both" else (options.backend,)
    with TemporaryDirectory(prefix="web-sql-") as tmp:
        sql = mysql_scripts(replay, Path(tmp)) if "mysql" in backends else None
        print(replay.canonical({key: run(replay, key, sql_dir=sql) for key in backends}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"Web 访问双 C 自比未通过，{exc}")
