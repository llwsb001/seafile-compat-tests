"""锁定原版造数及双 C 自比。所有 ZIP 操作在单独的停写副本上执行。"""

import argparse
import hashlib
import json
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import quote
from uuid import UUID

HERE = Path(__file__).resolve().parent
objects = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_fixture.py")))
web = SimpleNamespace(**runpy.run_path(str(HERE / "web_access_fixture.py")))
share, data, cc, require = web.share, web.data, web.cc, web.require
MANIFEST = "23a5d3add2ba8fb2c2dd08719818211513f62ef3eaac7f30c101e6e7cca42bb8"
ZIP = "12387c95be3009313fc8223875b268be0cfdfe299a50bac0e5177ca499bc7b53"
BROWSER = "browser-zip-and-file-links"
CONFIG = {
    "internal": None, "lifecycle": "lifecycle", "zip-encrypted": None,
    "zip-expiry": "zip-expiry", "zip-size-limit": "zip-size-limit",
    "zip-windows-encoding": "zip-windows-encoding",
}
PHASES = ("steps", "after_restart", "after_c_handoff")
ISSUE, QUERY = web.ISSUE, web.QUERY
PROGRESS, CANCEL = "seafile_query_zip_progress", "cancel_zip_task"
MULTI = {"parent_dir": "/归档", "file_list": ["a/same.txt", "b/same.txt", "报告.txt", "空"], "is_windows": 0}
DIRECTORY = {"obj_id": "$root", "dir_name": "归档", "parent_dir": "/", "is_windows": 0}


def plan():
    manifest = cc.frozen("v7/manifest.json", MANIFEST)
    profiles = cc.frozen("v7/zip.json", ZIP)["profiles"]
    require(manifest["v2_manifest_sha256"] == data.MANIFEST
            and profiles.keys() == (set(CONFIG) - {"internal", "lifecycle"}) | {BROWSER}
            and all(p["snapshot"] == "permissions" for p in profiles.values()), "v7 ZIP 输入与 v2 不符")
    browser = profiles.pop(BROWSER)
    # 同文件里的 /f/ 另需 Seahub。这里仅取其前缀的连续 21 个 ZIP 步骤。
    steps = browser["steps"]
    boundary = next(i for i, s in enumerate(steps) if s["name"] == "share-download")
    require(boundary == 21 and steps[boundary - 1]["name"] == "invalid-zip-selection", "ZIP 步骤不完整")
    browser["steps"] = steps[:boundary]
    profiles["internal"] = browser
    for name in ("zip-expiry", "zip-windows-encoding"):
        require(profiles[name]["c_setup"] == browser["c_setup"], "造数步骤不同")
    profiles["lifecycle"] = {"steps": []}
    supplement(profiles)
    for spec in profiles.values():
        for phase in PHASES:
            if phase in spec:
                spec[phase] = with_stats(spec[phase])
    return profiles


def issue(alias, op="download-dir", selection=DIRECTORY, once=1, *, reject=False):
    request = [ISSUE, "$repo", {"json": selection}, op, "$owner", once]
    return {"name": "prepare-" + alias, "rpc": request, **({} if reject else {"capture": alias})}


def progress(alias, name=None, ready=True):
    return {"name": name or alias + "-ready",
            "zip_progress": {"token": "$" + alias, "readiness": "ready" if ready else "once"}}


def download(alias, name=None, *, kind=None, path=None, method="GET", headers=None):
    http = {"method": method, "path": path or "/zip/{" + alias + "}", "headers": headers or {}}
    if kind:
        http.update(response="zip", zip_encoding="utf-8", response_date_filename=kind in ("multi", "stream"))
    return {"name": name or "download-" + alias, "http": http, "kind": kind}


def name_steps():
    # 原版实测的子项前缀。空根没有子项，唯一的目录条目保留原名。
    for alias, name, prefix in (
        ("name-many", "foo///", "foo/"),
        ("name-one", "foo/", "foo/"),
        ("name-plain", "foo", "foo/"),
        ("name-only", "////", "////"),
        ("name-middle", "/foo//bar/", "/foo//bar/"),
        ("name-empty", "foo///", None),
    ):
        selection = {**DIRECTORY, "dir_name": name}
        if prefix is None:
            selection["obj_id"] = "0" * 40
        yield issue(alias, selection=selection)
        yield {**progress(alias), "file_count": 0 if prefix is None else 3}
        yield {**download(alias, kind="empty" if prefix is None else "folder"),
               "dir_name": name, "entry_prefix": name if prefix is None else prefix}
        yield progress(alias, alias + "-removed", False)


def queue_steps(stream):
    # 先后五次打开同一块并等待，每次检查进度后再提交下一项。第六项选用不受租约影响的文件。
    for n in range(5):
        alias = f"worker{n}"
        yield {**issue(alias), "hold": n == 0}
        yield {**progress(alias, alias + "-blocked", False), "partial": True}
    yield issue("queued", "download-multi", stream)
    yield {**progress("queued", "sixth-waiting", False), "queued": True}
    yield {"name": "cancel-in-progress", "rpc": [CANCEL, "$worker0"], "release": True}
    yield progress("queued")
    yield progress("worker0", "in-flight-canceled", False)
    yield progress("worker0", "in-flight-removed", False)
    yield download("worker0", "in-flight-no-archive")
    for n in range(1, 5):
        alias = f"worker{n}"
        yield progress(alias)
        yield download(alias, headers={"if-modified-since": "now"})
    yield download("queued", kind="stream")


def supplement(profiles):
    internal = profiles["internal"]
    steps = internal["steps"]
    stream = {"parent_dir": "/", "file_list": ["stream.bin"]}
    steps += [
        {"name": "missing-progress", "rpc": [PROGRESS, "$missing"]},
        {"name": "missing-cancel", "rpc": [CANCEL, "$missing"]},
        issue("missing-tree", selection={**DIRECTORY, "obj_id": "f" * 40}, reject=True),
        issue("empty-dir-name", selection={**DIRECTORY, "dir_name": ""}, reject=True),
        issue("missing-parent", "download-multi", {**MULTI, "parent_dir": "/missing"}, reject=True),
        issue("empty-list", "download-multi-link", {**MULTI, "file_list": []}, reject=True),
        issue("missing-entry", "download-multi", {**MULTI, "file_list": ["报告.txt", "none"]}, reject=True),
        issue("link", "download-dir-link"), progress("link"),
        download("link", "invalid-url", path="/zip/{link}/extra"),
        download("link", "head-with-range", kind="folder", method="HEAD", headers={"Range": "bytes=0-3"}),
        progress("link", "link-removed", False),
        issue("repeat", "download-multi", MULTI, once=0), progress("repeat"),
        download("repeat", kind="multi", headers={"If-None-Match": "*", "Range": "bytes=0-3"}),
        download("repeat", "repeat-no-archive"), progress("repeat", "repeat-removed", False),
        issue("stream", "download-multi", stream), progress("stream"), download("stream", kind="stream"),
        progress("stream", "stream-removed", False),
        *name_steps(),
        *queue_steps(stream),
        issue("restart"), progress("restart"),
    ]
    for phase, old, new in (("after_restart", "restart", "handoff"), ("after_c_handoff", "handoff", "original")):
        internal[phase] = [
            progress(old, old + "-progress-lost", False), download(old, old + "-token-lost"),
            issue(new), progress(new),
        ]
        if phase == "after_c_handoff":
            internal[phase].extend([download(new, kind="folder"), progress(new, "original-removed", False)])
    for op in ("download-dir", "download-dir-link", "download-multi", "download-multi-link"):
        # 外部模式只签发令牌。使用无效的目录选择以确认这里完全不解析对象。
        profiles["lifecycle"]["steps"] += [
            issue(op, op, {"dir_name": "归档"}), progress(op, op + "-absent", False),
            {"name": op + "-cancel", "rpc": [CANCEL, "$" + op]},
            {"name": op + "-query", "rpc": [QUERY, "$" + op]},
            {"name": op + "-consumed", "rpc": [QUERY, "$" + op]},
        ]


def with_stats(steps):
    result = []
    for step in steps:
        result.append(step)
        if "http" in step:
            result.append({"name": step["name"] + "-stats", "rpc": ["pop_event", "seaf_server.stats"]})
    result.append({"name": steps[-1]["name"] + "-drained", "rpc": ["pop_event", "seaf_server.stats"]})
    return result


def config(backend, name):
    return web.config(backend, name) + {
        "zip-expiry": "web_token_expire_time=1\n",
        "zip-size-limit": "max_download_dir_size=1\n",
        "zip-windows-encoding": "[zip]\nwindows_encoding=GBK\n",
    }.get(name, "")


def probe(api, server, process, config_text, name, **payload):
    cc.connect(api, server)
    scripts = [HERE / "ccnet_probe.py", HERE / "web_access_probe.py", HERE / "zip_tasks_archive.py",
               Path(api.__file__).with_name("c_identity.py")]
    if any(s.get("hold") for s in payload.get("steps", [])):
        scripts.append(HERE / "cross_transfer_probe.py")
    for script in scripts:
        api.docker("cp", script, f"{server.container_id}:/tmp/{script.name}")
    result = server.run(HERE / "zip_tasks_probe.py", {
        "pid": process["pid"], "config": config_text, "external": name == "lifecycle", **payload,
    })
    require(result["client_sha256"] == web.CLIENT_SHA and result["port"] == (None if name == "lifecycle" else 8082),
            "客户端摘要或监听端口不符")
    process.update(port=result["port"], repo_count=result["repo_count"])
    return result


def restore(api, db, snapshot, info):
    if db is not None:
        require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == info["mysql_image"],
                "MySQL 镜像与原版建表实例不符")
        db.restore(snapshot)
        identity = db.query("SELECT @@server_uuid")
        require(str(UUID(identity)) == identity, "MySQL 实例标识无效")
        return identity


def verify_seed(api, root, db, symbols, inputs):
    """核对统计头、归档树、文件和实际块。密文块只在下载后与解密明文对照。"""
    rows, _ = objects.first.stopped(api, root, db)
    heads = {}
    for role, count, size in (("repo", 5, 1_262_201), ("encrypted", 1, 18)):
        rid = symbols[role]
        head = objects.target(rows, "Branch", rid)[3]
        require(objects.target(rows, "RepoOwner", rid)[2] == symbols["owner"]
                and objects.target(rows, "RepoSize", rid)[2:] == [size, head]
                and objects.target(rows, "RepoFileCount", rid)[2] == count, "造数统计头或所有者不符")
        heads[role] = head

        def fs(oid):
            return json.loads(objects.object_data(root, rid, "fs", oid))

        def entries(oid):
            return {entry["name"]: entry["id"] for entry in fs(oid)["dirents"]}

        def check_file(oid, key):
            obj = fs(oid)
            content = b"".join(objects.object_data(root, rid, "blocks", bid) for bid in obj["block_ids"])
            same = hashlib.sha256(content).hexdigest() == inputs[key]["sha256"]
            require(content and obj["size"] == inputs[key]["size"] and same == (role == "repo"), "归档来源块不符")

        top = entries(objects.commit(root, rid, head)["root_id"])
        if role == "encrypted":
            require(top["归档"] == symbols["encrypted_root"], "加密目录归属不符")
            check_file(entries(top["归档"])["报告.txt"], "content_a")
            continue
        original = entries(symbols["root"])
        large = entries(symbols["large_root"])
        require(top["归档"] == symbols["large_root"] and original["空"] == "0" * 40
                and original["报告.txt"] == symbols["file_id"] == entries(original["a"])["same.txt"]
                and large == {**original, "large.bin": large["large.bin"]}, "原目录树或超限样本不符")
        check_file(original["报告.txt"], "content_a")
        check_file(entries(original["b"])["same.txt"], "content_b")
        check_file(large["large.bin"], "large_content")
        check_file(top["stream.bin"], "stream")
    return heads


def prepare(api, backend, tmp, programs, sql_dir, profiles):
    initial, root = tmp / "v2", tmp / "source"
    initial.mkdir()
    root.mkdir()
    if backend == "mysql" and sql_dir is None:
        sql_dir = objects.mysql_scripts(api, tmp)
    snapshot, source = data.prepare(api, backend, initial, "granted", sql_dir)
    browser = profiles["internal"]
    selected = {key: {k: profiles[key][k] for k in ("c_setup", "symbols", "inputs")}
                for key in ("internal", "zip-encrypted", "zip-size-limit")}
    with cc.sandbox(api, snapshot) as db:
        source["mysql_uuid"] = restore(api, db, snapshot, source)
        source["v2_sha256"] = api.digest([share.database(api, initial, db), data.storage(api, initial)])
        expected = config(backend, "internal")
        with api.CServer(initial, db) as server:
            process = web.identify(api, server, backend, db, True, programs, expected)
            result = probe(api, server, process, expected, "internal", setup=selected)
            server.stop_and_export(root)
        storage = data.storage(api, root)
        symbols = {**browser["symbols"], **result["objects"]}
        source["heads"] = verify_seed(api, root, db, symbols, result["inputs"])
        source.update(process=process, storage=storage, database_sha256=share.database(api, root, db),
                      v2_manifest=data.MANIFEST, v7_manifest=MANIFEST, v7_zip=ZIP,
                      cases=result["cases"], objects=result["objects"], inputs=result["inputs"])
        snapshot = db.snapshot() if db is not None else None
    return SimpleNamespace(root=root, snapshot=snapshot, source=source, symbols=symbols)


def run_profile(api, backend, seed, db, uuid, factory, programs, name, spec):
    with TemporaryDirectory(prefix="zip-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        storage, before = data.storage(api, current), share.database(api, current, db)
        require(storage == seed.source["storage"] and before == seed.source["database_sha256"], "停写输入还原不完整")
        result = {"input_sha256": api.digest([before, storage]), "database_sha256": before,
                  "storage_sha256": storage["sha256"], "processes": [], "cases": [], "issued": {},
                  "polls": {}, "archives": {}, "previous": [], "mysql_uuid": uuid}
        expected = config(backend, name)
        previous = None
        symbols = dict(seed.symbols)
        if name == "zip-encrypted":
            symbols.update(repo=symbols["encrypted"], root=symbols["encrypted_root"], **spec["symbols"])
        if name == "zip-size-limit":
            symbols["root"] = symbols["large_root"]
        for phase in PHASES:
            if phase not in spec:
                continue
            after = Path(tmp) / phase
            after.mkdir()
            launch = None if phase == "after_c_handoff" else factory
            with (launch or api.CServer)(current, db, web_profile=CONFIG[name]) as server:
                process = web.identify(api, server, backend, db, launch is None, programs, expected)
                result["processes"].append(process)
                remote = f"{server.container_id}:/tmp/zip-restart"
                save = {"steps": "restart", "after_restart": "handoff"}.get(phase) if name == "internal" else None
                if previous:
                    relay = Path(tmp) / previous
                    require(api.file_sha256(relay) == result["issued"][previous], "前一进程签发值不符")
                    api.docker("cp", relay, remote)
                    result["previous"].append(result["issued"][previous])
                report = probe(api, server, process, expected, name, steps=spec[phase], symbols=symbols, save=save,
                               inputs=spec.get("inputs"), previous=previous, prior_sha256=result["issued"].get(previous))
                require(process["repo_count"] == seed.source["process"]["repo_count"] + 1, "实际业务库数量不符")
                result["cases"].extend({**case, "phase": phase} for case in report["cases"])
                for key in ("issued", "polls", "archives"):
                    require(not result[key].keys() & report[key].keys(), f"{key} 别名重复")
                    result[key].update(report[key])
                if "wait_ns" in report:
                    result["wait_ns"] = report["wait_ns"]
                server.stop_and_export(after)
                if save:
                    api.docker("cp", remote, Path(tmp) / save)
                previous = save
            require(data.storage(api, after) == storage and share.database(api, after, db) == before,
                    f"{name} {phase} ZIP 操作改变了数据库或存储对象")
            current = after
        return result


def verify_download_name(case, name):
    filename = name + ".zip"
    expected = f"attachment;filename*=utf-8''{quote(filename, safe='')};filename=\"{filename}\""
    actual = [value for key, value in case["headers"] if key.lower() == "content-disposition"]
    require(actual == [expected] and case["temp_files"] == 0, "下载文件名未保留原名或归档未清除")


def check_trace(api, spec, result):
    """除了同端逐字自比，还要证明没有漏发、漏收或把错误终态当作成功。"""
    steps = [(phase, step) for phase in PHASES for step in spec.get(phase, [])]
    cases = result["cases"]
    require(len(cases) == len(steps), "ZIP 步骤数量不符")
    issued, archives = set(), set()
    for (phase, step), case in zip(steps, cases):
        name = step["name"]
        require((case["phase"], case["name"]) == (phase, name) and case["raw"], "ZIP 阶段、名称或原文不符")
        if "http" in step:
            http = step["http"]
            if http.get("response") == "zip":
                archives.add(name)
                require(case["status"] == 200 and case["zip"]
                        and (case["size"] > 0 or http["method"] == "HEAD"), "ZIP 未实际下载")
                if "dir_name" in step:
                    verify_download_name(case, step["dir_name"])
            elif name == "invalid-url":
                require(case["status"] == 400 and case["temp_files"] == 1, "无效 URL 消费了任务")
            elif http.get("headers"):
                require(case["status"] == 304 and not case["size"], "条件请求未命中")
            elif name in ("canceled-archive-unavailable", "in-flight-no-archive", "repeat-no-archive",
                          "oversized-archive-cannot-download"):
                require(case["status"] == 500, "缺少任务的令牌处理不符")
            else:
                require(case["status"] == 403, "缺失或过期令牌未拒绝")
            continue
        request = step.get("rpc") or [PROGRESS, step["zip_progress"]["token"]]
        require(case["method"] == request[0] and case["request"] == api.digest(request) and case["decoded"],
                f"{name} ZIP 请求或原版解码不符")
        if alias := step.get("capture"):
            issued.add(alias)
            require(case["alias"] == alias and case["result"] == "issued", "签发别名不符")
        if request[0] == PROGRESS:
            verify_progress(step, case["result"])
    require(issued == result["issued"].keys() and archives == result["archives"].keys(), "签发或归档记录缺失")


def verify_progress(step, value):
    name = step["name"]
    if name in ("locked-archive-fails", "oversized-archive-fails"):
        reason = "internal error" if name == "locked-archive-fails" else "size too large"
        require(value == {"zipped": 0, "total": 1, "failed": 1, "failed_reason": reason, "canceled": 0},
                "失败终态不符")
        return
    if "file_count" in step:
        zipped = total = step["file_count"]
    elif step.get("partial"):
        zipped, total = 1, 3
    elif step.get("queued"):
        zipped, total = 0, 1
    elif name in ("read-canceled-progress", "in-flight-canceled"):
        zipped, total = (3 if name == "read-canceled-progress" else 2), 3
    elif name == "expired-token-progress-still-visible" or step.get("zip_progress", {}).get("readiness") == "ready":
        zipped = total = 1 if name in ("encrypted-archive-ready", "stream-ready", "queued-ready") else 3
    else:
        require(value is None, "无任务时仍有进度")
        return
    canceled = int(name in ("read-canceled-progress", "in-flight-canceled"))
    require(value == {"zipped": zipped, "total": total, "failed": 0, "failed_reason": "", "canceled": canceled},
            f"{name} 进度或取消时点不符")


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "基线或后端不符")
    profiles = plan()
    programs, runs, seen = {}, {name: [] for name in CONFIG}, set()
    with TemporaryDirectory(prefix="zip-seed-") as tmp:
        seed = prepare(api, backend, Path(tmp), programs, sql_dir, profiles)
        source = seed.source
        for factory in [None, None] + ([candidate] if candidate is not None else []):
            with cc.sandbox(api, seed.snapshot) as db:
                for name in CONFIG:
                    uuid = restore(api, db, seed.snapshot, source)
                    require(db is None or uuid != source["mysql_uuid"], "MySQL 实例与造数实例相同")
                    try:
                        result = run_profile(api, backend, seed, db, uuid, factory, programs, name, profiles[name])
                    except subprocess.CalledProcessError as exc:
                        raise ValueError(f"{backend} 第 {len(runs[name]) + 1} 份副本 {name} 探针失败") from exc
                    check_trace(api, profiles[name], result)
                    for value in result["issued"].values():
                        require(value not in seen, "跨场景重复签发")
                        seen.add(value)
                    runs[name].append(result)
                    cc.compare(api, runs[name], {"backend": backend, "container": source["process"]["container"]})
        reports = {}
        for name, copies in runs.items():
            cases = copies[0]["cases"]
            reports[name] = {
                "sha256": api.digest(cases), "cases": cases, "calls": len(cases),
                "config_sha256": hashlib.sha256(config(backend, name).encode()).hexdigest(),
                "instances": [{k: v for k, v in r.items() if k != "cases"} for r in copies],
            }
        return {"backend": backend, "candidate_checked": candidate is not None,
                "c_revision": share.REVISION, "client": share.CLIENT, "client_sha256": web.CLIENT_SHA,
                "source": source, "programs": programs, "profiles": reports,
                "sha256": api.digest({k: v["sha256"] for k, v in reports.items()}),
                "calls": sum(report["calls"] for report in reports.values())}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rust-root", type=Path, required=True)
    parser.add_argument("--backend", choices=("sqlite", "mysql", "both"), default="both")
    options = parser.parse_args()
    sys.path.insert(0, str(options.rust_root.resolve() / "ci/baseline"))
    import replay
    backends = ("sqlite", "mysql") if options.backend == "both" else (options.backend,)
    print(replay.canonical({key: run(replay, key) for key in backends}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, RuntimeError, subprocess.SubprocessError) as exc:
        sys.exit(f"ZIP 双 C 自比未通过，{exc}")
