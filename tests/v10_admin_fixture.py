# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""用同一份已安装发行包重放双端 v10 管理与普通库导入。"""

import argparse
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
import traceback
from types import SimpleNamespace

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
PROBE = HERE / "v10_admin_probe.py"
checks = SimpleNamespace(**runpy.run_path(str(HERE / "v10_admin_checks.py")))
inputs = checks.inputs
two = SimpleNamespace(**runpy.run_path(str(HERE / "two_client_fixture.py")))
live, hub, build, require = two.live, two.hub, two.build, two.require
objects, target = two.dav.objects, two.dav.target
SERVER = "5d2237c201934bb576ff06ed1a2b51fa31cb69a3"
ARCHIVE = "279cb259f79179397a533cebe3b4706e1d899e8628018970d05693654b2533ed"
FSCK = "/opt/c/bin/seaf-fsck"
FSCK_SHA = "5f32e01fb0f98cdc64d287b206d53e8d0d8c41ebcb794c08bf4e8e1bfbc7ed11"


def install(api, root, repo, package):
    source = root / "install_release.py"
    source.write_bytes(subprocess.check_output(["git", "-C", repo, "--no-replace-objects", "show",
                                               SERVER + ":tools/install_release.py"]))
    dest = root / "installed"
    metadata = runpy.run_path(str(source))["install"](package, dest)
    binary = dest / "seafile/bin/seaf-server"
    require(metadata["c_revision"] == api.REVISION == hub.build.C and metadata["sha256"] == ARCHIVE
            and metadata["revision"] == SERVER and metadata["seahub"] == hub.build.HUB
            and metadata["entries"]["seafile/bin/seaf-server"]["sha256"] == api.file_sha256(binary),
            "发行归档或客户端来源不符")
    return binary


def identity(api, server, backend, db, original, programs):
    info = two.web.identify(api, server, backend, db, original, programs, two.web.config(backend, "internal"))
    live.network(api, server.container_id, "none" if db is None else "container:" + db.container_id)
    return dict(**info, binary=server.evidence["binary"], socket=server.evidence["socket"])


def prepare(api, folder, backend, sql_dir, programs):
    initial, root = folder / "initial", folder / "seed"
    initial.mkdir()
    root.mkdir()
    dump, source = two.data.prepare(api, backend, initial, "granted", sql_dir)
    with two.cc.sandbox(api, dump) as db:
        source.update(mysql_uuid=two.dav.base.restore(api, db, dump, source), v2_manifest=two.data.MANIFEST)
        with api.CServer(initial, db) as server:
            source["process"] = identity(api, server, backend, db, True, programs)
            calls = objects.first.Session(api, server, db, [])
            (call,), _ = calls.probe([["seafile_create_repo", "v10-work", inputs.DESC, inputs.OWNER,
                                       None, 2, None, None]])
            repo = call["typed"]["ret"]
            require(json.loads(call["text"]) == {"ret": repo}, "建库解码不符")
            server.stop_and_export(root)
        rows, _, _ = two.sql.stopped(api, root, db)
        head = target(rows, "Branch", repo)[3]
        commit = objects.commit(root, repo, head)
        require(target(rows, "RepoOwner", repo)[2] == inputs.OWNER and commit["parent_id"] is None
                and commit["root_id"] == two.dav.v1.ZERO and commit["repo_name"] == "v10-work",
                "原版初始普通库不符")
        source.update(repo=repo, head=head, storage=two.data.storage(api, root))
        return root, db.snapshot() if db else None, source


def settle(server, db, repo, result):
    total = sum(map(len, inputs.FILES.values()))
    count = len(inputs.FILES)
    if result["phase"] == "takeover":
        total += sum(map(len, inputs.AFTER.values()))
        count += 1
    end = time.monotonic() + 30
    while True:
        rows = live.poll(server, db)
        require(target(rows, "Branch", repo)[2:] == ["master", result["head"]], "实际 master 不符")
        if ([r[2:] for r in rows["RepoSize"] if r[1] == repo] == [[total, result["head"]]]
                and [r[2] for r in rows["RepoFileCount"] if r[1] == repo] == [count]):
            return rows, dict(size=total, count=count, head=result["head"])
        require(time.monotonic() < end, "容量和文件数未收敛")
        time.sleep(.1)


def phase(api, backend, db, sql_dir, current, dest, factory, programs, payload):
    first = payload["phase"] == "first"
    instance = (factory or api.CServer)(current, db)
    if first:
        instance.web_env.update(ENABLE_NOTIFICATION_SERVER="true", INNER_NOTIFICATION_SERVER_URL=live.probe.URL)
    with instance as server:
        process = identity(api, server, backend, db, factory is None, programs)
        two.cc.connect(api, server)
        scripts = [*live.SCRIPTS, "live_notifications_probe", "two_client_relay", "two_client_probe", "v10_admin_case"]
        for script in [*(HERE / (n + ".py") for n in scripts), Path(api.__file__).with_name("c_identity.py")]:
            api.docker("cp", script, f"{server.container_id}:/tmp/{script.name}")
        request = dict(payload, backend=backend, pid=process["pid"])
        if first:
            with live.notification_db(api, server, db, sql_dir) as mysql:
                dependency = live.start_service(api, server, mysql, db is None)
                result = server.run(PROBE, request, timeout=180)
                result["notification_db"] = dependency
        else:
            result = server.run(PROBE, request, timeout=180)
        checks.listeners(process, result.get("listeners"))
        require(result["hub"]["peer_pid"] == process["pid"] and result["client_sha256"] == two.web.CLIENT_SHA
                and result["hub"]["backend"] == backend and result["hub"]["python"] == "3.12.12"
                and result["hub"]["client"] == two.dav.share.CLIENT
                and result["hub"].get("mysql_uuid") == (db.query("SELECT @@server_uuid") if db else None),
                "Seahub、核心或数据库归属不符")
        observed, stats = settle(server, db, payload["repo"], result)
        server.stop_and_export(dest)
        rows, rest, counters = two.sql.stopped(api, dest, db)
        require(live.probe.token_fingerprints(rows) == observed, "停服后业务行改变")
        result.update(process=process, stats=stats, database_sha256=api.digest([rows, rest, counters]),
                      storage=two.data.storage(api, dest))
        return result, rows, rest, counters


def fsck(api, image, root, db, repo):
    """在已停写数据的独立文件副本执行原版 -s。只连接同一隔离 MySQL 的业务库。"""
    network = "container:" + db.container_id if db else "none"
    env = db.env if db else {}
    before = db.snapshot() if db else None
    container = api.docker("create", "--pull=never", "--network", network, "--init",
                           *[part for key in env for part in ("-e", key)], image, "sleep", "120",
                           env={**os.environ, **env})
    try:
        live.network(api, container, network)
        api.docker("cp", root, f"{container}:/tmp/check")
        api.docker("start", container)
        api.docker("exec", container, "mkdir", "-p", "/tmp/check/ccnet", "/tmp/check/seafile-data/tmpfiles")
        api.docker("exec", container, "chown", "0", "/tmp/check/seafile-data")
        config = two.web.config("mysql" if db else "sqlite", "internal")
        api.docker("exec", "-i", container, "tee", "/tmp/check/seafile.conf", data=config.encode())
        require(api.docker("exec", container, "sha256sum", FSCK).split()[0] == FSCK_SHA, "fsck 二进制不符")

        def checksum():
            # 对文件副本原地计算，宿主仅接收汇总摘要。
            script = """from hashlib import sha256
from pathlib import Path
root = Path('/tmp/check')
digest = sha256()
for path in sorted(root.rglob('*')):
    if path.is_file():
        digest.update(str(path).encode() + b'\\0' + sha256(path.read_bytes()).digest())
print(digest.hexdigest())"""
            return api.docker("exec", container, "uv", "run", "--offline", "--no-project", "python", "-B", "-c", script)

        files = checksum()
        argv = ["-F", "/tmp/check", "-c", "/tmp/check/ccnet", "-d", "/tmp/check/seafile-data", "-s", repo]
        out = api.docker("exec", container, FSCK, *argv)
        require(f"Running fsck for repo {repo}." in out
                and f"Checking file system integrity of repo v10-renamed({repo[:8]})..." in out
                and f"Fsck finished for repo {repo[:8]}." in out
                and not any(k in out for k in ("WARNING", "ERROR", "missing", "damaged", "corrupted")),
                "原版 fsck 诊断不符")
        require(files == checksum() and (not db or before == db.snapshot()), "原版只读检查改动了副本")
        return dict(sha256=FSCK_SHA, container=container, checked=repo, output=api.digest(out), files=files)
    finally:
        api.docker("rm", "--force", "--volumes", container)


def run_copy(api, backend, root, dump, source, sql_dir, factory, programs, consumers):
    with two.cc.sandbox(api, dump) as db, TemporaryDirectory(prefix="admin-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        uuid = two.dav.base.restore(api, db, dump, source)
        require(not db or uuid != source["mysql_uuid"], "复用了造数实例")
        rows, rest, counters = two.sql.stopped(api, current, db)
        storage = two.data.storage(api, current)
        require(storage == source["storage"] and not rows["RepoUserToken"], "快照对象或授权不符")
        if db:
            live.network(api, db.container_id, "none")
            db._admin(b"CREATE DATABASE seahub_db CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci;"
                      b"GRANT ALL ON seahub_db.* TO 'seafile'@'%';")
        result = dict(input_sha256=api.digest([rows, rest, counters, storage]), mysql_uuid=uuid)
        request = dict(repo=source["repo"], head=source["head"])
        history, other = checks.start(current, source)
        for name in ("first", "restart", "takeover"):
            dest = Path(tmp) / name
            dest.mkdir()
            if name == "takeover":
                result["fsck"] = fsck(api, programs["image"], current, db, source["repo"])
            row, rows, rest, counters = phase(api, backend, db, sql_dir, current, dest,
                                              None if name == "takeover" else factory,
                                              programs, dict(request, phase=name))
            result[name] = row
            if name != "restart":
                row["commits"] = checks.published(dest, history, row)
            else:
                require(row["head"] == history.head and all(row[key] == result["first"][key]
                        for key in ("files", "stats", "storage", "database_sha256")), "重启改变已确认的内容或业务库")
            if name == "first":
                require(row.get("reserved_read") == (two.probe.manifest(inputs.SEED) if not db else None),
                        "保留写锁下的 Web 读回不符")
                checks.sync(row, consumers, two)
                dependency = row["notification_db"]
                require(dependency["dedicated"] is (db is None) and (not db or dependency["uuid"] == uuid),
                        "通知服务连错副本")
            require(row["files"] == two.probe.manifest(inputs.FILES)
                    and (name != "takeover" or row["after"] == two.probe.manifest({**inputs.FILES, **inputs.AFTER})),
                    "重启或原版续写后文件不符")
            checks.extra_commits(dest, rows, history, other, result["first"])
            history.verify(dest, other)
            row["stable_sha256"] = checks.database(api, rows, rest, counters, result["first"], history)
            request.update(head=row["head"], refs=result["first"]["refs"])
            current = dest
        return result


def compare(copies):
    first = copies[0]
    ids = [item[k]["process"]["container"] for item in copies for k in ("first", "restart", "takeover")]
    ids.extend(c["fsck"]["container"] for c in copies)
    ids.extend(c["first"]["notification_db"]["container"] for c in copies)
    require(len(set(ids)) == len(ids), "复用了容器")
    require(len({c["first"]["notification_db"]["uuid"] for c in copies}) == len(copies), "复用了数据库")
    for row in copies[1:]:
        require(row["input_sha256"] == first["input_sha256"], "同端停写输入不符")
        for key in ("admin", "search", "files"):
            require(row["first"][key] == first["first"][key], key + " 结果不同")
        for phase_name in ("first", "restart", "takeover"):
            require(row[phase_name]["stable_sha256"] == first[phase_name]["stable_sha256"],
                    phase_name + " 业务行、主键或表结构不同")


def run(args, report):
    image = build.checked_image()
    consumers = build.artifacts(image)
    report.update(image=image, consumers=consumers, baseline=hub.LIVE_BASELINE,
                  seahub=hub.build.HUB, desktop=build.CLIENT)
    with TemporaryDirectory(prefix="admin-api-") as folder, hub.baseline(
            args.server_repo, Path(folder), image, live_download=True) as (api, sql_dir):
        binary = install(api, Path(folder), args.server_repo, args.candidate)
        read_server = runpy.run_path(str(hub.RUNTIME / "read_server.py"))["ReadServer"]

        def candidate(path, db):
            mysql = {"mysql_id": db.container_id, "mysql_env": db.env} if db is not None else {}
            return read_server(path, binary, image, **mysql)

        report.update(c_revision=api.REVISION, binary=api.file_sha256(binary))
        programs, copies = {}, []
        root, dump, source = prepare(api, Path(folder), args.backend, sql_dir, programs)
        report.update(source=source, copies=copies, programs=programs)
        for label, factory in (("C1", None), ("C2", None), ("Rust", candidate)):
            print(args.backend, label, flush=True, file=sys.stderr)
            with two.dav.step(f"{args.backend} {label}"):
                try:
                    item = run_copy(api, args.backend, root, dump, source, sql_dir, factory, programs, consumers)
                except subprocess.CalledProcessError as exc:
                    lines = [str(f.lineno) for f in traceback.extract_tb(exc.__traceback__) if f.filename == __file__]
                    raise ValueError(f"隔离进程退出 {exc.returncode}，入口行 {lines}") from None
                copies.append(dict(label=label, **item))
                if len(copies) >= 2:
                    compare(copies)
        require(programs["candidate"] == report["binary"] and programs["image"] == image, "候选进程不符")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-repo", required=True, type=Path)
    parser.add_argument("--candidate", required=True, type=Path)
    parser.add_argument("--backend", choices=("sqlite", "mysql"), required=True)
    args = parser.parse_args()
    report = dict(backend=args.backend, revision=SERVER, archive=ARCHIVE, verified=False)
    try:
        run(args, report)
        report["verified"] = True
    finally:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))


if __name__ == "__main__":
    main()
