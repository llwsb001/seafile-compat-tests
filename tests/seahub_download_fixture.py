"""仅在隔离容器回环上模拟 v7 Seahub 检查，重放登录文件和文件分享路径。"""

import argparse
import hashlib
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import quote

HERE = Path(__file__).resolve().parent
download = SimpleNamespace(**runpy.run_path(str(HERE / "web_download_fixture.py")))
archive, cc, web = download.base, download.cc, download.web
data, share, require = download.data, download.share, download.require
PHASES = download.PHASES
ROOT, NESTED, SEALED = "hub-root", "hub-nested", "hub-sealed"
CONFIG = {ROOT: ROOT, NESTED: NESTED, SEALED: NESTED}
SITES = {ROOT: "/", NESTED: "/seafile/"}
LOCKED = "Repo is encrypted. Please provide password to view it."
INVALID = "Invalid file_path\n"
MISSING = "00000000-0000-0000-0000-000000000000"
AGENT = {"User-Agent": "fixture/7", "X-Forwarded-For": "192.0.2.10, 127.0.0.1"}


def expect(step, callback, obj=None, *, status=200, error=None, span=None):
    return {**step, "callback": callback, "object": obj, "status": status, "error": error, "span": span}


def repeat(step, name, **headers):
    spec = step["http"]
    return {"name": name, "http": {**spec, "headers": {**spec.get("headers", {}), **headers}}}


def authorize(name, route, *, op="download", headers=None, **expected):
    request = route["request"]
    rid = "{" + request["repo"][1:] + "}" if request["repo"].startswith("$") else request["repo"]
    spec = download.get(name, f"/repos/{rid}/files/" + quote(request["file"]),
                        {"Authorization": "Token " + request["token"], **(headers or {})})
    spec["http"]["query"] = {"op": op}
    return expect(spec, route, **expected)


def share_link(name, repo, path, *, headers=None, **expected):
    token = hashlib.sha256(("synthetic-share:" + name).encode()).hexdigest()[:24]
    route = {"request": {"token": token, "cookie": None}, "status": 200,
             "response": {"repo_id": repo, "file_path": path, "parent_dir": "", "share_type": "f"}}
    return expect(download.get(name, "/f/" + token + "/", headers), route, **expected)


def unlock(name, repo="$encrypted"):
    return {"name": name, "rpc": ["seafile_set_passwd", repo, "$owner", "$password"]}


def query_steps(original, route):
    # 这些输入需要保留原始分隔符、重复项和百分号。不能先经字典或 urlencode 规范化。
    for name, query, result in (
        ("first-op-valid", "op=view&op=unknown", "view"),
        ("first-op-invalid", "op=unknown&op=view", "invalid"),
        ("first-op-empty", "op=&op=view", "invalid"),
        ("encoded-op-value", "op=%76iew", "invalid"),
        ("encoded-op-key", "%6Fp=view", "missing"),
        ("uppercase-op-key", "OP=view", "view"),
        ("uppercase-op-value", "op=VIEW", "invalid"),
        ("empty-op", "op=", "missing"),
        ("semicolon-op", "op=view;op=unknown", "view"),
    ):
        step = repeat(original, name)
        step["http"].pop("query")
        step["http"]["path"] += "?" + query
        if result == "view":
            yield {**expect(step, route, "$small"), "operation": "view"}
        else:
            message = "No operation\n" if result == "missing" else "Operation is neither view or download\n"
            yield expect(step, None, status=400, error=message)


def root_profile(browser):
    steps = browser["steps"][34:]
    require(len(steps) == 10 and all(s["http"]["path"].startswith("/repos/") for s in steps),
            "v7 登录下载步骤缺失")
    normal, empty, folder, missing, virtual, secret = browser["seahub"]
    # 原 v7 模拟服务对未匹配的请求返回 403。这里还核对收到的是该次请求的合成凭据。
    denied = {"request": {**normal["request"], "token": steps[6]["http"]["headers"]["Authorization"].split()[1]},
              "status": 403, "response": {"error_msg": "Access denied"}}
    require(denied["request"] != normal["request"], "拒绝样本与正常样本相同")
    frozen = [
        expect(steps[0], normal, "$small"),
        expect(steps[1], normal, "$small", status=206, span=[0, 3]),
        expect(steps[2], normal, status=304),
        expect(steps[3], empty, "$empty"),
        expect(steps[4], virtual, "$small"),
        expect(steps[5], secret, "$secret"),
        expect(steps[6], denied, status=403, error="Access denied"),
        expect(steps[7], missing, status=400, error=INVALID),
        expect(steps[8], folder, status=400, error=INVALID),
        expect(steps[9], None, status=400, error="No operation\n"),
    ]
    no_auth = {**steps[0]["http"], "headers": {}}
    form = download.get("form-operation", no_auth["path"],
                        {**steps[6]["http"]["headers"], "Content-Type": "application/x-www-form-urlencoded"},
                        method="POST")
    form["http"]["body"] = "op=view"
    both = {**normal, "request": {**normal["request"], "cookie": empty["request"]["cookie"]}}
    absent = {**normal, "request": {**normal["request"], "repo": MISSING}}
    other = {**secret, "response": {"user": "reader@example.test"}}
    large = {**normal, "request": {**normal["request"], "file": "browser/large.bin"}}
    main = [
        expect(repeat(steps[5], "before-unlock"), secret, "$secret", status=400, error=LOCKED),
        next(s for s in browser["steps"] if s["name"] == "unlock-for-http"),
        *frozen,
        *query_steps(steps[0], normal),
        expect(form, {**denied, "status": 429, "response": None}, status=429, error="(null)"),
        expect(repeat(steps[6], "denied-empty-body"), {**denied, "response": None},
               status=403, error="(null)"),
        expect({"name": "no-credentials", "http": no_auth}, None, status=400, error="Both token and cookie are not set\n"),
        expect({"name": "invalid-operation", "http": {**no_auth, "query": {"op": "other"}}}, None,
               status=400, error="Operation is neither view or download\n"),
        expect(repeat(steps[0], "token-and-cookie", Cookie=both["request"]["cookie"], **AGENT), both, "$small"),
        expect(repeat(steps[6], "denied-before-etag", **{"If-None-Match": "$small"}), denied,
               status=403, error="Access denied"),
        expect(repeat(steps[0], "ignore-modified-since", **{"If-Modified-Since": "now"}), normal, "$small"),
        expect(repeat(steps[5], "other-user-locked"), other, "$secret", status=400, error=LOCKED),
        authorize("missing-repo", absent, status=400, error="Bad repo id\n"),
        authorize("callback-no-user", {**normal, "response": {}}, status=500, error="Internal server error\n"),
        authorize("large-crosses-block", large, obj="$large", headers={"Range": "bytes=8388603-8388613"},
                  status=206, span=[8388603, 8388613]),
        share_link("virtual-link", "$virtual", "/" + browser["symbols"]["name"], obj="$small"),
        share_link("encrypted-link", "$encrypted", "/secret.txt", obj="$secret", headers={"Range": "bytes=0-3"}),
    ]
    return {
        "steps": main,
        "after_restart": [
            expect(repeat(steps[5], "restart-locked"), secret, "$secret", status=400, error=LOCKED),
            expect(repeat(steps[5], "etag-before-key", **{"If-None-Match": "$secret"}), secret, status=304),
            unlock("restart-unlock"), expect(repeat(steps[5], "restart-decrypted"), secret, "$secret"),
        ],
        "after_c_handoff": [
            expect(repeat(steps[4], "handoff-virtual"), virtual, "$small"),
            unlock("handoff-unlock"), expect(repeat(steps[5], "handoff-decrypted"), secret, "$secret"),
        ],
    }


def nested_profile(browser):
    steps = browser["steps"][21:]
    require(len(steps) == 7 and all(s["http"]["path"].startswith("/f/") for s in steps), "v7 分享步骤缺失")
    link, denied, expired, missing, directory = browser["seahub"]
    frozen = [
        expect(steps[0], link, "$file_id"),
        expect(steps[1], link, "$file_id", status=206, span=[0, 3]),
        expect(steps[2], link, status=304),
        *(expect(s, rule, status=rule["status"], error=rule["response"]["error_msg"])
          for s, rule in zip(steps[3:6], [denied, expired, missing], strict=True)),
        expect(steps[6], directory, status=400, error="Link type mismatch"),
    ]
    preview = repeat(steps[0], "share-preview", **AGENT)
    preview["http"]["query"] = {"op": "view"}
    extra = repeat(steps[0], "share-extra-path")
    extra["http"].update(path=extra["http"]["path"] + "ignored", query={"op": "other"})
    return {
        "steps": [
            *frozen,
            expect(download.get("directory-route", steps[6]["http"]["path"].replace("/f/", "/d/", 1)),
                   None, status=404),
            expect(preview, link, "$file_id"), expect(extra, link, "$file_id"),
            expect(repeat(steps[0], "share-suffix", Range="bytes=-1"), link, "$file_id", status=206, span=[17, 17]),
            expect(repeat(steps[0], "share-invalid-range", Range="bytes=99-"), link, "$file_id", status=416),
            expect(repeat(steps[3], "share-denied-before-etag", **{"If-None-Match": "$file_id"}), denied,
                   status=403, error=denied["response"]["error_msg"]),
            share_link("share-missing-path", "$repo", "/missing", status=400, error=INVALID),
            share_link("share-missing-repo", MISSING, "/missing", status=400, error="Bad repo id\n"),
            expect(repeat(steps[0], "share-malformed"), {**link, "response": {}},
                   status=500, error="Internal server error\n"),
        ],
        "after_restart": [
            expect(repeat(steps[0], "share-restart"), link, "$file_id"),
            expect(repeat(steps[2], "share-restart-conditional"), link, status=304),
        ],
        "after_c_handoff": [expect(repeat(steps[0], "share-handoff"), link, "$file_id")],
    }


def sealed_profile(browser):
    normal = browser["seahub"][0]
    route = {**normal, "request": {**normal["request"], "file": "sealed.txt"}}
    locked = {"obj": "$object", "status": 400, "error": LOCKED}
    return {
        "steps": [
            authorize("sealed-locked", route, **locked),
            share_link("sealed-link-locked", "$repo", "/sealed.txt", **locked),
            unlock("sealed-unlock", "$repo"),
            authorize("sealed-plain", route, obj="$object", op="view", headers={"Range": "bytes=0-3"}),
            share_link("sealed-link-plain", "$repo", "/sealed.txt", obj="$object"),
        ],
        "after_restart": [
            share_link("sealed-link-restart", "$repo", "/sealed.txt", **locked),
            unlock("sealed-restart-unlock", "$repo"), authorize("sealed-restart", route, obj="$object"),
        ],
        "after_c_handoff": [
            authorize("sealed-handoff-locked", route, **locked),
            unlock("sealed-handoff-unlock", "$repo"), share_link("sealed-handoff", "$repo", "/sealed.txt", obj="$object"),
        ],
    }


def plan():
    browser = cc.frozen("v7/download.json", download.DOWNLOAD)["profiles"][download.BROWSER]
    links = cc.frozen("v7/zip.json", archive.ZIP)["profiles"][archive.BROWSER]
    profiles = {ROOT: root_profile(browser), NESTED: nested_profile(links), SEALED: sealed_profile(browser)}
    for spec in profiles.values():
        for phase in PHASES:
            spec[phase] = download.with_events(spec[phase])
    return profiles


def prepare(api, backend, root, programs, sql_dir):
    profiles, links = download.plan(), archive.plan()
    main, sealed = download.prepare(api, backend, root, programs, sql_dir, profiles)
    directory = root / "links"
    directory.mkdir()
    nested = archive.prepare(api, backend, directory, programs, sql_dir, links)
    main.source["zip"] = nested.source
    nested.count = nested.source["process"]["repo_count"] + 1
    nested.check = [nested.symbols["repo"], "/归档/报告.txt", nested.symbols["file_id"]]
    sealed.symbols.update(profiles[download.LIFE]["symbols"])
    main.inputs, nested.inputs, sealed.inputs = profiles["internal"]["inputs"], links["internal"]["inputs"], {}
    return {ROOT: main, NESTED: nested, SEALED: sealed}


def probe(api, server, process, expected, **payload):
    cc.connect(api, server)
    for script in (HERE / "ccnet_probe.py", HERE / "web_access_probe.py", HERE / "zip_tasks_archive.py",
                   HERE / "zip_tasks_probe.py", HERE / "web_download_http.py", HERE / "web_download_probe.py",
                   HERE / "v7_seahub.py", Path(api.__file__).with_name("c_identity.py")):
        api.docker("cp", script, f"{server.container_id}:/tmp/{script.name}")
    result = server.run(HERE / "seahub_download_probe.py", {"pid": process["pid"], "config": expected, **payload})
    require(result["client_sha256"] == web.CLIENT_SHA and result["port"] == 8082
            and result["site_root"] == payload["site_root"], "客户端、端口或回调前缀不符")
    process.update(port=result["port"], repo_count=result["repo_count"], binary=server.evidence["binary"],
                   socket=server.evidence["socket"], site_root=result["site_root"])
    return result


def run_profile(api, backend, seed, db, uuid, factory, programs, name, spec):
    with TemporaryDirectory(prefix="hub-download-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        storage, before = data.storage(api, current), share.database(api, current, db)
        require(storage == seed.source["storage"] and before == seed.source["database_sha256"], "停写输入还原不完整")
        result = {"input_sha256": api.digest([before, storage]), "database_sha256": before,
                  "storage_sha256": storage["sha256"], "processes": [], "cases": [], "issued": {},
                  "polls": {}, "http": {}, "previous": [], "mysql_uuid": uuid, "stopped": {}}
        expected = web.config(backend, "internal")
        for phase in PHASES:
            after = Path(tmp) / phase
            after.mkdir()
            launch = None if phase == "after_c_handoff" else factory
            with (launch or api.CServer)(current, db, web_profile=CONFIG[name]) as server:
                process = web.identify(api, server, backend, db, launch is None, programs, expected)
                result["processes"].append(process)
                report = probe(api, server, process, expected, steps=spec[phase], symbols=seed.symbols,
                               inputs=seed.inputs, site_root=SITES[CONFIG[name]], check=seed.check)
                require(process["repo_count"] == seed.count, "实际业务库数量不符")
                result["cases"].extend({**case, "phase": phase} for case in report["cases"])
                for key in ("polls", "http"):
                    require(not result[key].keys() & report[key].keys(), f"{key} 别名重复")
                    result[key].update(report[key])
                server.stop_and_export(after)
            stopped = api.digest([share.database(api, after, db), data.storage(api, after)])
            require(stopped == result["input_sha256"], f"{name} {phase} 下载改变了业务库或存储对象")
            result["stopped"][phase] = stopped
            current = after
        return result


def check_trace(api, name, spec, result):
    download.check_trace(api, name, spec, result)
    expected = [step for phase in PHASES for step in spec[phase] if "http" in step]
    observed = [case for case in result["cases"] if "status" in case]
    for step, case in zip(expected, observed, strict=True):
        record = result["http"][case["name"]]
        rule = step["callback"]
        callback = case["callback"]
        require(case["status"] == step["status"] and (rule is None) == (callback is None)
                == (record["callback_sha256"] is None), f"{step['name']} 状态或回调次数不符")
        if rule is not None:
            require(callback["kind"] == ("repo" if "repo" in rule["request"] else "share")
                    and callback["status"] == rule["status"] and callback["request"] and callback["response"]
                    and record["callback_sha256"], "缺少实际回调或结果")


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "原版版本或后端不符")
    profiles = plan()
    programs, runs = {}, {name: [] for name in CONFIG}
    with TemporaryDirectory(prefix="hub-download-seed-") as tmp:
        seeds = prepare(api, backend, Path(tmp), programs, sql_dir)
        source = seeds[ROOT].source
        containers = {source["process"]["container"], source["zip"]["process"]["container"]}
        require(len(containers) == 2, "原版造数实例重复")
        for factory in [None, None] + ([candidate] if candidate is not None else []):
            with cc.sandbox(api, seeds[ROOT].snapshot) as db:
                for name, spec in profiles.items():
                    seed = seeds[name]
                    uuid = archive.restore(api, db, seed.snapshot, seed.source)
                    require(not db or all(uuid != s.source["mysql_uuid"] for s in seeds.values()),
                            "MySQL 实例与造数实例相同")
                    try:
                        result = run_profile(api, backend, seed, db, uuid, factory, programs, name, spec)
                    except subprocess.CalledProcessError as exc:
                        raise ValueError(f"{backend} 第 {len(runs[name]) + 1} 份 {name} 回放失败") from exc
                    check_trace(api, name, spec, result)
                    for process in result["processes"]:
                        require(process["container"] not in containers, "服务容器重复")
                        containers.add(process["container"])
                    runs[name].append(result)
                    cc.compare(api, runs[name], {"backend": backend, "container": source["process"]["container"]})
        reports = {}
        config = web.config(backend, "internal")
        for name, copies in runs.items():
            cases = copies[0]["cases"]
            reports[name] = {
                "sha256": api.digest(cases), "cases": cases, "calls": len(cases), "site_root": SITES[CONFIG[name]],
                "config": config, "config_sha256": hashlib.sha256(config.encode()).hexdigest(),
                "instances": [{k: v for k, v in r.items() if k != "cases"} for r in copies],
            }
        return {"backend": backend, "candidate_checked": candidate is not None, "mock_seahub": True,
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
        sys.exit(f"Seahub 模拟回调双 C 自比未通过，{exc}")
