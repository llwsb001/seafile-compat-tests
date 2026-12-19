"""从锁定原版的停写副本回放 /files/ 与 /blks/。不连接宿主的服务。"""

import argparse
import hashlib
import json
from pathlib import Path
import runpy
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
base = SimpleNamespace(**runpy.run_path(str(HERE / "zip_tasks_fixture.py")))
keys = SimpleNamespace(**runpy.run_path(str(HERE / "library_keys_fixture.py")))
cc, web, data, share, objects, require = base.cc, base.web, base.data, base.share, base.objects, base.require
MANIFEST = base.MANIFEST
DOWNLOAD = "089efb259f4a9e3e93f5b37d2221c2ca9e041608cb947f1de74b2a1bba2f43ee"
AUTH = "ec2b851605bea5333a16f2f630b311f40431f1d358958630f6a5fee92389f2b7"
BROWSER = "browser-download"
LIFE, ACCOUNT, EXPIRY = "web-token-lifecycle", "web-encrypted-account-scope", "web-token-expiry"
CONFIG = {"internal": None, LIFE: "download-single", ACCOUNT: None, EXPIRY: "zip-expiry"}
PHASES = base.PHASES
ISSUE, QUERY = web.ISSUE, web.QUERY
STATS = ["pop_event", "seaf_server.stats"]
BLOCK = "/blks/{block_token}/{block}"
FILE = "/files/{download}/{name}"
KELVIN = "/files/{view}/a.m%E2%84%AAv"  # mKv 中的 U+212A 转小写后为 k。
SAVE = {("internal", "steps"): "restart", ("internal", "after_restart"): "handoff",
        (LIFE, "steps"): "download_token"}


def issue(alias, obj="$small", op="download", *, repo="$repo", once=0):
    return {"name": "issue-" + alias, "rpc": [ISSUE, repo, obj, op, "$owner", once], "capture": alias}


def query(alias, name, valid=False):
    return {"name": name, "rpc": [QUERY, "$" + alias], "access": valid}


def get(name, path=FILE, headers=None, *, method="GET", **extra):
    return {"name": name, "http": {"method": method, "path": path, "headers": headers or {}}, **extra}


def supplement(profiles):
    internal = profiles["internal"]
    conditional = {"if-modified-since": "now"}
    internal["steps"] += [
        query("download", "reusable-after-download", True),
        get("link-full", "/files/{link_token}/{name}"),
        get("link-last-byte", "/files/{link_token}/{name}", {"Range": "bytes=-1"}),
        get("head-range", headers={"Range": "bytes=0-3"}, method="HEAD"),
        get("mixed-case-range", headers={"rAnGe": "bytes=2-4"}),
        get("first-range-wins", headers={"Range": "bytes=0-1", "range": "bytes=3-4"}),
        get("range-trailing-space", headers={"Range": "bytes=0-1 "}),
        get("range-over-buffer", "/files/{large_token}/large.bin", {"Range": "bytes=-65537"}),
        get("if-none-match-ignored", headers={"If-None-Match": "$small"}),
        get("cache-before-range", headers={**conditional, "Range": "bytes=9-2"}),
        get("literal-plus", "/files/{download}/a+b.TXT/ignored?query=1"),
        get("escaped-slash", "/files/{download}/a%2Fb.txt"),
        get("quoted-name", "/files/{download}/a%22b%5Cc.txt"),
        get("empty-filename", "/files/{download}/"),
        get("non-ascii-extension", "/files/{download}/report.%E6%96%87"),
        get("kelvin-full", KELVIN),
        get("kelvin-range", KELVIN, {"Range": "bytes=0-3"}),
        get("svg-range", "/files/{view}/sample.SVG", {"Range": "bytes=0-3"}),
        get("keep-alive-file", connection="open"), get("reuse-for-block", BLOCK, connection="reuse"),
        get("abort-large", "/files/{large_token}/large.bin", connection="abort"),
        get("after-abort", headers={"Range": "bytes=0-3"}),
        get("block-cache", BLOCK, conditional), get("block-range-ignored", BLOCK, {"Range": "bytes=0-3"}),
        get("block-head", BLOCK, method="HEAD"),
        get("existing-block-outside-file", "/blks/{block_token}/{first}"),
        issue("big_blocks", "$large", "downloadblks"),
        get("second-large-block", "/blks/{big_blocks}/{second}"),
        issue("view_blocks", op="downloadblks", repo="$virtual"),
        get("virtual-block", "/blks/{view_blocks}/{block}", {"user-agent": "FIREFOX"}),
        get("block-wrong-op-cache", "/blks/{download}/{block}", conditional),
        get("block-wrong-op", "/blks/{download}/{block}", connection="silent"),
        get("file-wrong-op", "/files/{block_token}/wrong.txt", conditional),
        get("bad-file-path", "/files/{download}"), get("bad-block-path", "/blks/{block_token}"),
        issue("absent", "$missing_block"), get("missing-file", "/files/{absent}/missing"),
        get("missing-file-cache", "/files/{absent}/missing", conditional),
        issue("absent_blocks", "$missing_block", "downloadblks"),
        get("missing-block-file", "/blks/{absent_blocks}/{block}"),
        issue("folder_blocks", "$folder", "downloadblks"),
        get("folder-not-file", "/blks/{folder_blocks}/{block}"),
        issue("cached_once", once=1), get("cache-consumes", "/files/{cached_once}/x", conditional),
        query("cached_once", "cached-token-gone"), get("cache-retry", "/files/{cached_once}/x", conditional),
        issue("single_block", op="downloadblks", once=1),
        get("block-first", "/blks/{single_block}/{block}"), get("block-again", "/blks/{single_block}/{block}"),
        query("single_block", "block-token-gone"),
        issue("restart"), query("restart", "live-before-restart", True),
    ]
    internal["after_restart"] = [
        query("restart", "query-old-after-restart"), get("old-after-restart", "/files/{restart}/old"),
        issue("handoff", op="downloadblks"), get("before-handoff", "/blks/{handoff}/{block}"),
        query("handoff", "live-before-handoff", True),
    ]
    internal["after_c_handoff"] = [
        query("handoff", "query-old-at-handoff"), get("old-at-handoff", "/blks/{handoff}/{block}"),
        issue("original", "$large"), get("original-file", "/files/{original}/large.bin"),
        issue("original_block", op="downloadblks"), get("original-block", "/blks/{original_block}/{block}"),
        issue("original_secret", "$secret", repo="$encrypted"),
        {"name": "original-unlock", "rpc": ["seafile_set_passwd", "$encrypted", "$owner", "$password"]},
        get("original-decrypted", "/files/{original_secret}/secret.txt"),
    ]
    profiles[LIFE]["steps"].append(query("single_token", "after-concurrency"))
    profiles[LIFE]["after_restart"].append(query("download_token", "query-after-restart"))
    profiles[ACCOUNT]["after_restart"] += [
        issue("sealed_blocks", "$object", "downloadblks"),
        get("locked-ciphertext-block", "/blks/{sealed_blocks}/{ciphertext}"),
    ]
    profiles[EXPIRY]["steps"][1:1] = [
        query("short_token", "before-expiry", True),
        issue("short_block", op="downloadblks", repo="$origin"), get("block-before-expiry", "/blks/{short_block}/{block}"),
    ]
    profiles[EXPIRY]["steps"] += [
        get("block-after-expiry", "/blks/{short_block}/{block}"),
        query("short_token", "expired-query"), query("short_block", "expired-block-query"),
    ]


def with_events(steps):
    result = []
    for step in steps:
        result.append(step)
        if "http" in step:
            result.append({"name": step["name"] + "-stats", "rpc": STATS})
    last = steps[-1]["name"]
    result.extend([{"name": last + "-drained", "rpc": STATS},
                   {"name": last + "-events", "rpc": ["pop_event", "seaf_server.event"]}])
    return result


def plan():
    manifest = cc.frozen("v7/manifest.json", MANIFEST)
    browser = cc.frozen("v7/download.json", DOWNLOAD)["profiles"][BROWSER]
    auth = cc.frozen("v7/auth.json", AUTH)["profiles"]
    profiles = {"internal": browser, **{name: auth[name] for name in (LIFE, ACCOUNT, EXPIRY)}}
    require(manifest["v2_manifest_sha256"] == data.MANIFEST
            and all(s["snapshot"] == "permissions" for s in profiles.values())
            and all(profiles[n]["archive"] == {"path": "v5/encryption-data.tar.gz", "sha256": keys.ARCHIVE}
                    for n in (LIFE, ACCOUNT))
            and profiles[LIFE]["config"] == {"fileserver": {"worker_threads": 1}}
            and profiles[EXPIRY]["config"] == {"fileserver": {"web_token_expire_time": 1}}, "v7 下载输入不符")
    # 后十项经 /repos/ 调用 Seahub，留给外部回调专项。
    require(len(browser["steps"]) == 44 and all(s["http"]["path"].startswith("/repos/")
            for s in browser["steps"][34:]), "浏览器下载步骤不完整")
    browser["steps"] = browser["steps"][:34]
    supplement(profiles)
    for spec in profiles.values():
        for phase in PHASES:
            if phase in spec:
                spec[phase] = with_events(spec[phase])
    return profiles


def config(backend, name):
    return web.config(backend, "internal") + {
        LIFE: "worker_threads=1\n", EXPIRY: "web_token_expire_time=1\n"
    }.get(name, "")


def probe(api, server, process, expected, **payload):
    cc.connect(api, server)
    for script in (HERE / "ccnet_probe.py", HERE / "web_access_probe.py", HERE / "zip_tasks_archive.py",
                   HERE / "zip_tasks_probe.py", HERE / "web_download_http.py", Path(api.__file__).with_name("c_identity.py")):
        api.docker("cp", script, f"{server.container_id}:/tmp/{script.name}")
    result = server.run(HERE / "web_download_probe.py", {"pid": process["pid"], "config": expected, **payload})
    require(result["client_sha256"] == web.CLIENT_SHA and result["port"] == 8082, "客户端摘要或 HTTP 端口不符")
    process.update(port=result["port"], repo_count=result["repo_count"], binary=server.evidence["binary"],
                   socket=server.evidence["socket"])
    return result


def entries(root, repo, oid):
    folder = json.loads(objects.object_data(root, repo, "fs", oid))
    return {e["name"]: e["id"] for e in folder["dirents"]}


def file_blocks(root, repo, oid, size):
    file = json.loads(objects.object_data(root, repo, "fs", oid))
    require(file["type"] == 1 and file["size"] == size, "文件对象类型或长度不符")
    blocks = file["block_ids"]
    require(len(set(blocks)) == len(blocks), "样本文件有重复块")
    return {bid: objects.object_data(root, repo, "blocks", bid) for bid in blocks}


def tree(root, rows, repo, owner, size, count):
    head = objects.target(rows, "Branch", repo)[3]
    require(objects.target(rows, "RepoOwner", repo)[2] == owner
            and objects.target(rows, "RepoSize", repo)[2:] == [size, head]
            and objects.target(rows, "RepoFileCount", repo)[2] == count, "造数所有者、统计或分支不符")
    return objects.commit(root, repo, head)


def verify_seed(api, root, db, s, inputs):
    rows, _ = objects.first.stopped(api, root, db)
    plain, encrypted, view = s["repo"], s["encrypted"], s["virtual"]
    total = sum(item["size"] for item in inputs.values())
    main = tree(root, rows, plain, s["owner"], total, 3)
    secret = tree(root, rows, encrypted, s["owner"], 25, 1)
    virtual = tree(root, rows, view, s["owner"], total, 3)
    folder = entries(root, plain, main["root_id"])["browser"]
    require(s["empty"] == "0" * 40 and folder == virtual["root_id"]
            and objects.target(rows, "VirtualRepo", view)[2:] == [plain, "/browser", main["commit_id"]]
            and entries(root, plain, folder) == {s["name"]: s["small"], "large.bin": s["large"], "empty.txt": s["empty"]}
            and secret["enc_version"] == 2 and entries(root, encrypted, secret["root_id"]) == {"secret.txt": s["secret"]},
            "虚拟库来源、普通或密文目录不符")
    for key, size, bids in (("small", 25, [s["block"]]), ("large", 9_437_189, [s["first"], s["second"]])):
        blocks = file_blocks(root, plain, s[key], size)
        require(list(blocks) == bids and hashlib.sha256(b"".join(blocks.values())).hexdigest()
                == inputs[key + "_source"]["sha256"], "明文块或次序不符")
    cipher, = file_blocks(root, encrypted, s["secret"], 25).values()
    require(len(cipher) == 32 and hashlib.sha256(cipher).hexdigest() != inputs["small_source"]["sha256"],
            "加密文件未以密文存储")
    return folder, {"repo": main["commit_id"], "virtual": virtual["commit_id"], "encrypted": secret["commit_id"]}


def prepare(api, backend, tmp, programs, sql_dir, profiles):
    initial, root = tmp / "v2", tmp / "source"
    initial.mkdir()
    root.mkdir()
    if backend == "mysql" and sql_dir is None:
        sql_dir = objects.mysql_scripts(api, tmp)
    snapshot, source = data.prepare(api, backend, initial, "granted", sql_dir)
    browser = profiles["internal"]
    with cc.sandbox(api, snapshot) as db:
        source["mysql_uuid"] = base.restore(api, db, snapshot, source)
        source["v2_sha256"] = api.digest([share.database(api, initial, db), data.storage(api, initial)])
        expected = config(backend, "internal")
        with api.CServer(initial, db) as server:
            process = web.identify(api, server, backend, db, True, programs, expected)
            result = probe(api, server, process, expected, setup=browser["c_setup"], inputs=browser["inputs"],
                           symbols=browser["symbols"])
            server.stop_and_export(root)
        captures = result["objects"]
        symbols = {**browser["symbols"], **captures}
        folder, heads = verify_seed(api, root, db, symbols, result["inputs"])
        source.update(process=process, heads=heads, storage=data.storage(api, root),
                      database_sha256=share.database(api, root, db), v2_manifest=data.MANIFEST, v7_manifest=MANIFEST,
                      v7_download=DOWNLOAD, v7_auth=AUTH, cases=result["cases"], objects={**captures, "folder": folder},
                      inputs=result["inputs"], polls=result["polls"])
        snapshot = db.snapshot() if db is not None else None
    main = SimpleNamespace(root=root, snapshot=snapshot, source=source, symbols={**symbols, "folder": folder},
                           count=process["repo_count"] + 2, check=[symbols["encrypted"], "/secret.txt", symbols["secret"]])
    # auth 中原有的 sealed.txt 来自冻结 v5，沿用它的数据库与对象，不替换为新造的加密文件。
    archived = tmp / "archive"
    archived.mkdir()
    root, snapshot, info = keys.restore(api, archived, backend, sql_dir)
    # 此处只读取 v5 归档，不沿用密钥专项的 RPC 和历史预期摘要。
    info.pop("v5")
    with cc.sandbox(api, snapshot) as db:
        info["mysql_uuid"] = base.restore(api, db, snapshot, info)
        rows, _ = objects.first.stopped(api, root, db)
        rid = profiles[LIFE]["symbols"]["repo"]
        commit = tree(root, rows, rid, browser["symbols"]["owner"], 47, 1)
        oid = entries(root, rid, commit["root_id"])["sealed.txt"]
        (bid, block), = file_blocks(root, rid, oid, 47).items()
        require(commit["enc_version"] == 2 and len(block) == 48, "冻结密文格式或长度不符")
        info.update(storage=data.storage(api, root), database_sha256=share.database(api, root, db),
                    archive_sha256=keys.ARCHIVE,
                    object=oid, ciphertext=bid, ciphertext_sha256=hashlib.sha256(block).hexdigest())
        count = len(rows["Repo"])
    source["v5"] = info
    auth = SimpleNamespace(root=root, snapshot=snapshot, source=info, symbols={"object": oid, "ciphertext": bid},
                           count=count, check=[rid, "/sealed.txt", oid])
    return main, auth


def run_profile(api, backend, seed, db, uuid, factory, programs, name, spec, inputs):
    with TemporaryDirectory(prefix="download-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        storage, before = data.storage(api, current), share.database(api, current, db)
        require(storage == seed.source["storage"] and before == seed.source["database_sha256"], "停写输入还原不完整")
        result = {"input_sha256": api.digest([before, storage]), "database_sha256": before,
                  "storage_sha256": storage["sha256"], "processes": [], "cases": [], "issued": {},
                  "polls": {}, "http": {}, "previous": [], "mysql_uuid": uuid, "stopped": {}}
        expected = config(backend, name)
        symbols = {**seed.symbols, **spec["symbols"]}
        if name == EXPIRY:
            symbols["origin"] = seed.symbols["repo"]
        previous = None
        for phase in PHASES:
            if phase not in spec:
                continue
            after = Path(tmp) / phase
            after.mkdir()
            launch = None if phase == "after_c_handoff" else factory
            with (launch or api.CServer)(current, db, web_profile=CONFIG[name]) as server:
                process = web.identify(api, server, backend, db, launch is None, programs, expected)
                result["processes"].append(process)
                save = SAVE.get((name, phase))
                # 交接值只经两次探针的内存管道传递。每次使用新的掩码，报告和磁盘只留摘要。
                mask = secrets.token_hex(36) if save else None
                report = probe(api, server, process, expected, steps=spec[phase], symbols=symbols,
                               inputs=inputs, previous=previous, save=save, mask=mask, check=seed.check)
                require(process["repo_count"] == seed.count, "实际业务库数量不符")
                result["cases"].extend({**case, "phase": phase} for case in report["cases"])
                for key in ("issued", "polls", "http"):
                    require(not result[key].keys() & report[key].keys(), f"{key} 别名重复")
                    result[key].update(report[key])
                for key in ("wait_ns", "concurrent"):
                    if key in report:
                        result[key] = report[key]
                if previous:
                    require(report["previous_sha256"] == previous["sha256"], "未使用上一进程签发值")
                    result["previous"].append(report["previous_sha256"])
                previous = ({"mask": mask, "encoded": report.pop("relay"), "alias": save,
                             "sha256": result["issued"][save]} if save else None)
                server.stop_and_export(after)
            stopped = api.digest([share.database(api, after, db), data.storage(api, after)])
            require(stopped == result["input_sha256"], f"{name} {phase} 下载改变了业务库或存储对象")
            result["stopped"][phase] = stopped
            current = after
        return result


def check_trace(api, name, spec, run):
    steps = [(phase, step, i) for phase in PHASES for step in spec.get(phase, [])
             for i in range(1, step.get("concurrency", 1) + 1)]
    require(len(steps) == len(run["cases"]), "步骤数量不符")
    issued, http = set(), set()
    for (phase, step, i), case in zip(steps, run["cases"]):
        label = step["name"] + (f"-{i}" if step.get("concurrency") else "")
        require(case["phase"] == phase and case["name"] == label and case["raw"], "步骤身份或原文不符")
        if "http" in step:
            http.add(label)
            record = run["http"][label]
            require(case["method"] == step["http"]["method"] and case["request"] == api.digest(step["http"])
                    and record["request_sha256"] and record["wire_sha256"]
                    and case["connection"] == step.get("connection", "close")
                    and (label == "block-head" or ("event_ctime" in record) == ("stats_bytes" in case))
                    and case["route"] == step["http"]["path"].split("/")[1]
                    and (case["status"] is None) == (step.get("connection") == "silent" or label == "range-trailing-space"), "HTTP 请求或连接不符")
        else:
            request = step["rpc"]
            require(case["method"] == request[0] and case["request"] == api.digest(request)
                    and case["decoded"] and case["error"] is None, "RPC 请求、响应或解码不符")
            if request[0] == ISSUE:
                issued.add(step["capture"])
                require(case["alias"] == step["capture"] and case["result"] == "issued", "未签发下载令牌")
    require(issued == run["issued"].keys() and http == run["http"].keys(), "签发或响应记录不完整")
    require(run["previous"] == [run["issued"][SAVE[name, p]] for p in PHASES if (name, p) in SAVE],
            "重启或接管凭据不符")
    phases = {phase for phase in PHASES if phase in spec}
    require(run["stopped"] == {phase: run["input_sha256"] for phase in phases}, "未检查全部停服副本")
    if name == LIFE:
        require(sorted(run["concurrent"]) == [200] + [403] * 7, "并发消费结果不符")
    if name == EXPIRY:
        require(run["wait_ns"] >= 3_000_000_000, "未实际等待到期")


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "原版版本或后端不符")
    profiles = plan()
    programs, runs, seen = {}, {name: [] for name in CONFIG}, set()
    with TemporaryDirectory(prefix="download-seed-") as tmp:
        main, auth = prepare(api, backend, Path(tmp), programs, sql_dir, profiles)
        source = main.source
        containers = {source["process"]["container"]}
        for factory in [None, None] + ([candidate] if candidate is not None else []):
            with cc.sandbox(api, main.snapshot) as db:
                for name, spec in profiles.items():
                    seed = auth if name in (LIFE, ACCOUNT) else main
                    uuid = base.restore(api, db, seed.snapshot, seed.source)
                    require(not db or uuid not in (source["mysql_uuid"], auth.source["mysql_uuid"]),
                            "MySQL 实例与造数实例相同")
                    try:
                        result = run_profile(api, backend, seed, db, uuid, factory, programs, name, spec,
                                             profiles["internal"]["inputs"])
                    except subprocess.CalledProcessError as exc:
                        raise ValueError(f"{backend} 第 {len(runs[name]) + 1} 份 {name} 回放失败") from exc
                    check_trace(api, name, spec, result)
                    for p in result["processes"]:
                        require(p["container"] not in containers, "服务容器重复")
                        containers.add(p["container"])
                    for digest in result["issued"].values():
                        require(digest not in seen, "跨场景重复签发")
                        seen.add(digest)
                    runs[name].append(result)
                    cc.compare(api, runs[name], {"backend": backend, "container": source["process"]["container"]})
        reports = {}
        for name, copies in runs.items():
            cases = copies[0]["cases"]
            reports[name] = {
                "sha256": api.digest(cases), "cases": cases, "calls": len(cases),
                "config": config(backend, name), "config_sha256": hashlib.sha256(config(backend, name).encode()).hexdigest(),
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
        sys.exit(f"文件及单块下载双 C 自比未通过，{exc}")
