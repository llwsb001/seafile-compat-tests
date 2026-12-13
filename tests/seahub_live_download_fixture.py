# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""在各自隔离的 v2 原版停写副本中实跑 Seahub 授权与文件下载。"""

import argparse
import hashlib
import json
from pathlib import Path
import re
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
PROBE = HERE / "seahub_live_download_probe.py"
probe = SimpleNamespace(**runpy.run_path(str(PROBE)))
hub = SimpleNamespace(**runpy.run_path(str(HERE / "seahub_fixture.py")))
base = SimpleNamespace(**runpy.run_path(str(HERE / "zip_tasks_fixture.py")))
objects, first = base.objects, base.objects.first
share, data, cc, require, build = hub.share, hub.data, hub.cc, hub.require, hub.build


def identify(api, server, backend, db, original, programs, image):
    process = share.identify(api, server, backend, db, original, programs)
    require(server.evidence["image"] == image and server.evidence["config"] == base.web.config(backend, "internal")
            and api.docker("inspect", "--format", "{{.Image}}", server.container_id) == image,
            "Seahub 镜像或服务配置不符")
    return {**process, "binary": server.evidence["binary"], "socket": server.evidence["socket"]}


def seed_files(api, server, db, source):
    session = first.Session(api, server, db, source["cases"])
    for alias, rid in probe.REPOS.items():
        body = probe.content(alias)
        requests = [[first.POST, rid, first.v1.INPUT, "/", probe.NAME, first.v1.OWNER],
                    [first.LOOKUP, rid, probe.PATH]]
        (post, lookup), _ = session.probe(requests, content=body)
        first.record(api, session.cases, alias + "-post", post, {"ret": 0})
        first.record(api, session.cases, alias + "-lookup", lookup, {"ret": probe.file_id(alias)})
    deadline = time.monotonic() + 20
    while True:
        calls, _ = session.probe([["seafile_server_repo_size", rid] for rid in probe.REPOS.values()])
        values = [json.loads(c["text"])["ret"] for c in calls]
        if values == [len(probe.content(alias)) for alias in probe.REPOS]:
            for alias, call in zip(probe.REPOS, calls, strict=True):
                first.record(api, session.cases, alias + "-size", call, {"ret": len(probe.content(alias))})
            break
        require(time.monotonic() < deadline and all(type(v) is int for v in values), "造数统计未收敛")
        source["polls"].append(api.digest(calls))
        time.sleep(.05)


def verify_seed(api, root, db, before):
    rows, _ = first.stopped(api, root, db)
    files = {}
    for alias, rid in probe.REPOS.items():
        body, oid = probe.content(alias), probe.file_id(alias)
        head = objects.target(rows, "Branch", rid)[3]
        previous = objects.target(before, "Branch", rid)[3]
        require(objects.target(rows, "RepoOwner", rid)[2] == first.v1.OWNER
                and objects.target(rows, "RepoSize", rid)[2:] == [len(body), head]
                and objects.target(rows, "RepoFileCount", rid)[2] == 1, "造数所有者或统计不符")
        commit = objects.commit(root, rid, head)
        require(commit["parent_id"] == previous and commit["creator_name"] == first.v1.OWNER, "提交父链或作者不符")
        entry, = json.loads(objects.object_data(root, rid, "fs", commit["root_id"]))["dirents"]
        block = hashlib.sha1(body).hexdigest()
        require(entry["name"] == probe.NAME and entry["id"] == oid and entry["size"] == len(body)
                and objects.object_data(root, rid, "fs", oid) == first.v1.fs_bytes(first.v1.file_object(body))
                and objects.object_data(root, rid, "blocks", block) == body, "目录项、文件或内容块不符")
        files[alias] = {"repo": rid, "head": head, "parent": previous, "path": probe.PATH, "oid": oid,
                        "block": block, "size": len(body), "sha256": hashlib.sha256(body).hexdigest()}
    return files


def prepare(api, backend, tmp, snapshot, sql_dir, programs, image):
    initial, root = tmp / "v2", tmp / "source"
    initial.mkdir()
    root.mkdir()
    dump, source = data.prepare(api, backend, initial, snapshot, sql_dir)
    with cc.sandbox(api, dump) as db:
        source.update(mysql_uuid=base.restore(api, db, dump, source), v2_manifest=data.MANIFEST,
                      snapshot=snapshot, cases=[], polls=[])
        source["v2_sha256"] = api.digest([share.database(api, initial, db), data.storage(api, initial)])
        before, _ = first.stopped(api, initial, db)
        with api.CServer(initial, db, web_profile="hub-root") as server:
            source["process"] = identify(api, server, backend, db, True, programs, image)
            seed_files(api, server, db, source)
            server.stop_and_export(root)
        source.update(files=verify_seed(api, root, db, before), storage=data.storage(api, root),
                      database_sha256=share.database(api, root, db))
        return root, db.snapshot() if db is not None else None, source


def verify(payload, result):
    require(result["snapshot"] == payload["snapshot"] and result["backend"] == payload["backend"]
            and result["pid"] == result["peer_pid"] == payload["pid"] and result["client"] == share.CLIENT
            and result["client_sha256"] == base.web.CLIENT_SHA and result["port"] == probe.PORT
            and result["python"] == "3.12.12", "服务端、原版客户端、端口或快照不符")
    pids = {result[k] for k in ("pid", "hub_pid", "redis_pid")}
    require(len(pids) == 3 and all(type(pid) is int and pid > 0 for pid in pids), "核心、Seahub 或 Redis 进程不符")
    snapshot = payload["snapshot"]
    allowed = 5 if snapshot == "granted" else 2
    counts = {"login": 4, "repo": 5, "link": 2, "create": 1, "delete": 1, "allowed": allowed, "denied": 7 - allowed}
    require(all(type(n) is int for k in ("counts", "effects") for n in result[k].values())
            and result["counts"] == counts
            and result["effects"] == {"accounts": 4, "credentials": 4, "links": 0, "stats": allowed},
            "登录、分享、回调或下载统计不符")
    expected = probe.expected_cases(snapshot)
    downloads = {case["name"] for case in expected if case["method"] in ("repo", "link")}
    require(result["polls"].keys() == downloads and all(type(n) is int and n >= 0 for n in result["polls"].values()),
            "轮询记录不完整")
    for case, row in zip(expected, result["cases"], strict=True):
        if case["name"] in downloads:
            status = case["status"]
            body = probe.content(case["library"]) if status == 200 else probe.ERRORS[status]
            case.update(size=len(body), body_sha256=hashlib.sha256(body).hexdigest())
            for key in (("raw_sha256", "stats_sha256") if status == 200 else ("raw_sha256",)):
                require(re.fullmatch("[a-f0-9]{64}", row[key]), "缺少原始响应或统计摘要")
                case[key] = row[key]
        require(row == case, "下载结果不符或有额外字段")


def run_copy(api, backend, root, dump, source, factory, programs, image):
    with cc.sandbox(api, dump) as db, TemporaryDirectory(prefix="hub-download-stop-") as tmp:
        uuid = base.restore(api, db, dump, source)
        before, storage = share.database(api, root, db), data.storage(api, root)
        require(before == source["database_sha256"] and storage == source["storage"]
                and (db is None or uuid != source["mysql_uuid"]), "停写输入未还原或数据库实例重复")
        dest = Path(tmp)
        with (factory or api.CServer)(root, db, web_profile="hub-root") as server:
            process = identify(api, server, backend, db, factory is None, programs, image)
            cc.connect(api, server)
            for script in (hub.PROBE, PROBE, HERE / "ccnet_probe.py", HERE / "zip_tasks_archive.py",
                           HERE / "zip_tasks_probe.py", HERE / "web_access_probe.py",
                           Path(api.__file__).with_name("c_identity.py")):
                api.docker("cp", script, f"{server.container_id}:/tmp/{script.name}")
            payload = {"pid": process["pid"], "backend": backend, "snapshot": source["snapshot"]}
            result = server.run(PROBE, payload, timeout=240)
            verify(payload, result)
            process.update({k: result[k] for k in ("peer_pid", "hub_pid", "redis_pid", "port", "client_sha256")})
            server.stop_and_export(dest)
        require(storage == data.storage(api, dest) and before == share.database(api, dest, db),
                "下载改变了核心业务库或存储对象")
    return {"processes": [process], "input_sha256": api.digest([before, storage]), "mysql_uuid": uuid,
            "database_sha256": before, "storage_sha256": storage["sha256"],
            **{k: result[k] for k in ("cases", "counts", "effects", "polls")}}


def run(api, backend, image, candidate=None, *, sql_dir=None):
    require(backend in ("sqlite", "mysql") and api.REVISION == build.C == share.REVISION, "服务端提交或后端不符")
    programs, profiles = {}, {}
    for snapshot in hub.SNAPSHOTS:
        with TemporaryDirectory(prefix="hub-download-") as tmp:
            root, dump, source = prepare(api, backend, Path(tmp), snapshot, sql_dir, programs, image)
            seed = {"backend": backend, "container": source["process"]["container"]}
            copies = [run_copy(api, backend, root, dump, source, None, programs, image) for _ in range(2)]
            digest = cc.compare(api, copies, seed)
            if candidate:
                copies.append(run_copy(api, backend, root, dump, source, candidate, programs, image))
                cc.compare(api, copies, seed)
            fields = ("cases", "counts", "effects")
            profiles[snapshot] = {"sha256": digest, "source": source, **{k: copies[0][k] for k in fields},
                                  "instances": [{k: v for k, v in copy.items() if k not in fields} for copy in copies]}
    return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": api.REVISION,
            "client": share.CLIENT, "programs": programs, "profiles": profiles,
            "calls": sum(len(profile["cases"]) for profile in profiles.values())}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("sqlite", "mysql", "both"), default="both")
    parser.add_argument("--server-repo", type=Path, help="Rust 主工作树")
    parser.add_argument("--candidate", type=Path, help="已构建的 Linux seaf-server，省略时仅作 C 自比")
    args = parser.parse_args(argv)
    server_repo = args.server_repo or build.checkout_root().parent / "seafile-server-rs"
    image = build.checked_image()
    backends = ("sqlite", "mysql") if args.backend == "both" else (args.backend,)
    with TemporaryDirectory(prefix="hub-launcher-") as tmp, \
            hub.baseline(server_repo, Path(tmp), image, live_download=True) as (api, sql_dir):
        candidate = None
        if args.candidate is not None:
            server_class = runpy.run_path(str(hub.RUNTIME / "read_server.py"))["ReadServer"]

            def candidate(path, db, *, web_profile):
                mysql = {"mysql_id": db.container_id, "mysql_env": db.env} if db is not None else {}
                return server_class(path, args.candidate, image, web_profile=web_profile, **mysql)

        results = {b: run(api, b, image, candidate, sql_dir=sql_dir) for b in backends}
        if args.candidate is not None:
            require(all(r["programs"]["candidate"] == api.file_sha256(args.candidate) for r in results.values()),
                    "候选产物摘要不符")
        print(api.canonical({
            "kind": "seahub-live-download", "both_backends": args.backend == "both", "results": results,
            "baseline": hub.LIVE_BASELINE, "seahub": build.HUB, "requirements": build.LOCK, "image": image,
        }))


if __name__ == "__main__":
    try:
        main()
    except subprocess.SubprocessError:
        sys.exit("Seahub 下载实测失败，隔离实例或探针异常")
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"Seahub 下载实测失败，{exc}")
