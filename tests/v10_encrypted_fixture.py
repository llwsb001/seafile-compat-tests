# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""在 v2 停服副本回放 v10 加密流程、发行包重启、原版只读检查和接管。"""

import argparse
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace
from uuid import uuid4

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
two = SimpleNamespace(**runpy.run_path(str(HERE / "two_client_fixture.py")))
checks = SimpleNamespace(**runpy.run_path(str(HERE / "v10_encrypted_objects.py")))
data = checks.data
live, hub, build, require = two.live, two.hub, two.build, two.require
SERVER = "5d2237c201934bb576ff06ed1a2b51fa31cb69a3"
ARCHIVE = "279cb259f79179397a533cebe3b4706e1d899e8628018970d05693654b2533ed"
PROBE = HERE / "v10_encrypted_probe.py"


def export(repo, dest, relative):
    dest.write_bytes(subprocess.check_output(["git", "-C", repo, "--no-replace-objects", "show",
                                              SERVER + ":" + relative]))


def install(api, root, repo, output):
    source = root / "install_release.py"
    export(repo, source, "tools/install_release.py")
    dest = root / "installed"
    require(api.file_sha256(output / "seafile-server-rust.tar.gz") == ARCHIVE, "发行包摘要不符")
    metadata = runpy.run_path(str(source))["install"](output, dest)
    binary = dest / "seafile/bin/seaf-server"
    require(metadata["c_revision"] == api.REVISION and metadata["sha256"] == ARCHIVE
            and metadata["revision"] == SERVER
            and metadata["entries"]["seafile/bin/seaf-server"]["sha256"] == api.file_sha256(binary),
            "发行包版本或服务程序不符")
    return binary


def connections(db):
    return int(db._admin(b"SELECT COALESCE(SUM(TOTAL_CONNECTIONS),0) FROM performance_schema.accounts "
                         b"WHERE USER='seafile'")) if db else 0


def check_fsck(api, image, db, source, repo, probe):
    env = db.env if db else {}
    mode = "container:" + db.container_id if db else "none"
    backend = "mysql" if db else "sqlite"
    exe = "/opt/c/bin/seaf-fsck"
    container = api.docker("create", "--pull=never", "--network", mode, "--init", "--ulimit", "core=0",
                           *[part for key in env for part in ("-e", key)],
                           image, "sleep", "300", env={**os.environ, **env})
    try:
        live.network(api, container, mode)
        api.docker("cp", probe, f"{container}:/tmp/fsck_probe.py")
        with TemporaryDirectory(prefix="enc-fsck-") as tmp:
            root = Path(tmp) / "case1"
            root.mkdir()
            (root / "seafile.conf").write_text(f"[database]\ntype = {backend}\ncreate_tables = false\n")
            (root / "ccnet").mkdir()
            shutil.copytree(source / "seafile-data", root / "data")
            # MySQL 停服导出只含 storage，原版维护程序要求 tmpfiles 目录存在。
            if db:
                (root / "data/tmpfiles").mkdir()
            inspector = SimpleNamespace(**runpy.run_path(str(probe)))
            initial = inspector.checksum(inspector.tree(root))
            api.docker("cp", root, f"{container}:/tmp/case1")
        api.docker("start", container)
        api.docker("exec", container, "chown", "0", "/tmp/case1/data")
        checksum = api.docker("exec", container, "sha256sum", exe).split()[0]
        args = ["-F", "/tmp/case1", "-c", "/tmp/case1/ccnet", "-d", "/tmp/case1/data", "-s", repo]
        payload = dict(case="case1", exe=exe, sha=checksum, steps=[dict(name="encrypted", argv=args)])
        start = connections(db)
        reply = json.loads(api.docker("exec", "-i", container, "uv", "run", "--offline", "--no-project",
                                     "python", "-B", "/tmp/fsck_probe.py", data=json.dumps(payload).encode()))
        step, = reply["steps"]
        require(reply["backend"] == backend and reply["initial"] == initial == step["before"]
                and step["executed_sha256"] == checksum and step["status"] == 0
                and not step["stderr"], "原版检查的程序、副本或退出状态不符")
        output = step["stdout"]
        expected = [f"[INFO] fsck.c(774): Running fsck for repo {repo}.",
                    f"[INFO] fsck.c(600): Checking file system integrity of repo {data.NAME}({repo[:8]})...",
                    f"[INFO] fsck.c(843): Fsck finished for repo {repo[:8]}."]
        messages = re.sub(r"^\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] ", "", output, flags=re.M)
        delta = connections(db) - start
        require(messages == "\n".join(expected) + "\n\n" and delta == int(db is not None),
                "锁定原版检查未完成、出现额外诊断或连接了其他实例")
        return dict(container=container, binary=exe, sha256=checksum, pid=step["pid"], argv=args,
                    before=initial, status=step["status"], stdout=output, mysql_connections=delta)
    finally:
        api.docker("rm", "--force", "--volumes", container)


def check_listeners(process, result):
    identity = {key: process[key] for key in ("pid", "binary", "sha256", "socket")}
    identity["http"] = dict(host="127.0.0.1", port=8082)
    require(result.get("listeners") == dict(before=identity, after=identity),
            "阶段前后核心程序、RPC 或回环 HTTP 监听归属不符")


def exercise(server, db, report, phase, consumers):
    process = report["processes"][-1]
    payload = dict(pid=process["pid"], backend=report["backend"], repo=report["repo"], phase=phase)
    if report["phases"]:
        last = list(report["phases"].values())[-1]
        payload.update(head=last["head"], files=last["files"])
    result = server.run(PROBE, payload, timeout=280)
    check_listeners(process, result)
    require(result["hub"]["peer_pid"] == process["pid"] and result["hub"]["client"] == two.dav.share.CLIENT
            and result["client_sha256"] == two.web.CLIENT_SHA, "实际消费者或进程身份不符")
    repo = report["repo"]
    files = result["files"]
    if phase != "write":
        require(all(files[k] == v for k, v in last["files"].items()), "新操作改变了原有文件或密文")
    if phase in ("write", "handoff"):
        stats_head = result["head"]
    else:
        stats_head = report["phases"]["handoff" if phase == "verify" else "write"]["head"]
    total = sum(len(data.FILES[name]) for name in files)
    until = time.monotonic() + 40
    while True:
        rows = two.sql.first.mysql_rows(db) if db else live.poll(server, db)
        require(two.dav.target(rows, "Branch", repo)[2:] == ["master", result["head"]], "业务分支不符")
        if ([r[2:] for r in rows["RepoSize"] if r[1] == repo] == [[total, stats_head]]
                and [r[2] for r in rows["RepoFileCount"] if r[1] == repo] == [len(files)]):
            break
        require(time.monotonic() < until, "已发布文件的容量、数量或统计提交未收敛")
        time.sleep(.1)
    result["records"] = [len(rows[name]) for name in ("RepoUserToken", "RepoTokenPeerInfo")]
    if phase == "write":
        checks.check_desktops(result, consumers["desktop_sha256"], two.probe.device)
        checks.check_sync(rows, result, repo)
    else:
        require(result["records"] == [0, 0], "迁移后仍有旧的同步记录")
    report["phases"][phase] = result
    return rows


def run_copy(api, image, backend, root, dump, source, factory, programs, probe, consumers):
    with two.cc.sandbox(api, dump) as db, TemporaryDirectory(prefix="enc-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        uuid = two.dav.base.restore(api, db, dump, source)
        require(db is None or uuid != source["mysql_uuid"], "复用造数实例")
        initial = two.sql.stopped(api, current, db)
        storage = two.data.storage(api, current)
        storage_root = root / "seafile-data/storage"
        other = {p.relative_to(storage_root).as_posix(): api.file_sha256(p)
                 for p in storage_root.rglob("*") if p.is_file()}
        require(storage == source["storage"] and not initial[0]["RepoUserToken"], "初始快照不符")
        report = dict(input_sha256=api.digest([initial, storage]), mysql_uuid=uuid, backend=backend,
                      repo=str(uuid4()), processes=[], phases={})
        for stage in ("first", "restart", "handoff", "verify"):
            dest = Path(tmp) / stage
            dest.mkdir()
            original = factory is None or stage in ("handoff", "verify")
            with (api.CServer if original else factory)(current, db) as server:
                process = two.web.identify(api, server, backend, db, original, programs,
                                           two.web.config(backend, "internal"))
                require(programs["image"] == image, "同步镜像不符")
                live.network(api, server.container_id, "none" if db is None else "container:" + db.container_id)
                two.cc.connect(api, server)
                scripts = [*live.SCRIPTS, "live_notifications_probe", "two_client_relay", "two_client_probe",
                           "v10_encrypted_data"]
                for script in [*(HERE / (n + ".py") for n in scripts), Path(api.__file__).with_name("c_identity.py")]:
                    api.docker("cp", script, f"{server.container_id}:/tmp/{script.name}")
                report["processes"].append(dict(**process, stage=stage, binary=server.evidence["binary"],
                                                socket=server.evidence["socket"], config=server.evidence["config"]))
                for phase in (("write", "migrate") if stage == "first" else (stage,)):
                    rows = exercise(server, db, report, phase, consumers)
                server.stop_and_export(dest)
            stopped = two.sql.stopped(api, dest, db)
            require(stopped[0] == rows, "停服前后业务行不一致")
            commits = checks.verify_storage(two.dav.objects, dest, other, report)
            require(commits[-1]["root_id"] == report["phases"][phase]["root"], "网页目录与停服根目录不符")
            stats = checks.check_database(initial, stopped, report["repo"], commits, report["phases"][phase]["files"])
            process = report["processes"][-1]
            process.update(storage=two.data.storage(api, dest), database=api.digest(stopped), stats=stats)
            if stage in ("restart", "verify"):
                previous = report["processes"][-2]
                require(all(process[k] == previous[k] for k in ("storage", "database", "stats")), "重启改变数据")
            report["history"] = commits
            if stage == "restart":
                report["fsck"] = check_fsck(api, image, db, dest, report["repo"], probe)
                require(stopped == two.sql.stopped(api, dest, db), "检查改动了原库")
            current = dest
        return report


def compare(copies):
    ids = [p["container"] for c in copies for p in [*c["processes"], c["fsck"]]]
    require(len(ids) == len(set(ids)) == 5 * len(copies), "核心或检查容器被复用")
    if copies[0]["backend"] == "mysql":
        require(len({c["mysql_uuid"] for c in copies}) == len(copies), "复用 MySQL 实例")
    require(len({c["repo"] for c in copies}) == len(copies), "新库 ID 重复")
    signatures = []
    seen_blocks = set()
    order = ("write", "migrate", "restart", "handoff", "verify")
    for copy in copies:
        phases = copy["phases"]
        require(phases.keys() == set(order), "缺少回放阶段")
        blocks = {b["id"] for f in phases["verify"]["files"].values() for b in f["blocks"]}
        require(len(blocks) == 4 and seen_blocks.isdisjoint(blocks), "不同文件或独立密文库复用了块")
        seen_blocks.update(blocks)
        names = {c["commit_id"]: i for i, c in enumerate(copy["history"])}
        signatures.append(dict(input=copy["input_sha256"], fsck=copy["fsck"]["sha256"],
                               codes=phases["write"]["codes"],
                               rows=[dict(head=names[row["head"]], records=row["records"], permissions=row["permissions"],
                                          files={k: v["sha256"] for k, v in row["files"].items()})
                                     for row in map(phases.get, order)],
                               stats=[dict(p["stats"], head=names[p["stats"]["head"]]) for p in copy["processes"]]))
    require(all(item == signatures[0] for item in signatures), "同后端回放结果不符")
    return signatures[0]


def run(args):
    image = build.checked_image()
    consumers = build.artifacts(image)
    server = args.server_repo.resolve()
    report = dict(image=image, consumers=consumers, baseline=hub.LIVE_BASELINE, seahub=hub.build.HUB,
                  desktop=build.CLIENT, package=ARCHIVE, revision=SERVER, results={})
    with TemporaryDirectory(prefix="enc-api-") as folder, hub.baseline(
            server, Path(folder), image, live_download=True) as (api, sql_dir):
        probe = Path(folder) / "fsck_probe.py"
        export(server, probe, "ci/baseline/fsck_probe.py")
        binary = install(api, Path(folder), server, args.candidate)
        read_server = runpy.run_path(str(hub.RUNTIME / "read_server.py"))["ReadServer"]

        def candidate(path, db):
            mysql = {"mysql_id": db.container_id, "mysql_env": db.env} if db is not None else {}
            return read_server(path, binary, image, **mysql)

        report.update(c_revision=api.REVISION, binary=api.file_sha256(binary))
        for backend in (("sqlite", "mysql") if args.backend == "both" else (args.backend,)):
            with TemporaryDirectory(prefix="enc-seed-") as tmp:
                root = Path(tmp)
                dump, source = two.data.prepare(api, backend, root, "granted", sql_dir, record_uuid=True)
                source.update(snapshot="granted", v2_manifest=two.data.MANIFEST, storage=two.data.storage(api, root))
                if backend == "mysql":
                    two.sql.first.TABLES["LastGCID"] = "repo_id,SHA2(client_id,256),gc_id"
                    two.sql.first.TABLES["RepoUserToken"] = "repo_id,email,SHA2(token,256)"
                    two.sql.first.TABLES["RepoTokenPeerInfo"] = "SHA2(token,256),peer_id,peer_ip,peer_name,sync_time,client_ver"
                else:
                    two.sql.first.TABLES.pop("LastGCID", None)
                programs, copies = {}, []
                report["results"][backend] = dict(source=source, programs=programs, copies=copies)
                for label, factory in (("C1", None), ("C2", None), ("Rust", candidate)):
                    print(backend, label, file=sys.stderr, flush=True)
                    item = run_copy(api, image, backend, root, dump, source, factory, programs, probe, consumers)
                    copies.append(dict(label=label, **item))
                    if len(copies) >= 2:
                        report["results"][backend]["matched"] = compare(copies)
                require(programs["candidate"] == report["binary"], "未使用安装的发行包")
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-repo", type=Path, required=True)
    parser.add_argument("--candidate", type=Path, required=True)
    parser.add_argument("--backend", choices=("sqlite", "mysql", "both"), default="both")
    print(json.dumps(run(parser.parse_args()), ensure_ascii=False))
