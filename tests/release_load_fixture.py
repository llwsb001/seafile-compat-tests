# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""按后端从同一份 v2 快照还原 C、C 和已安装的 Rust 核心，分别持续运行后交给原版。"""

import argparse
from contextlib import closing
import json
from hashlib import sha256, shake_256
from math import ceil, isfinite
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
PROBE = HERE / "release_load_probe.py"
two = SimpleNamespace(**runpy.run_path(str(HERE / "two_client_fixture.py")))
live, hub, build, require = two.live, two.hub, two.build, two.require
SERVER = "5d2237c201934bb576ff06ed1a2b51fa31cb69a3"
ARCHIVE = "279cb259f79179397a533cebe3b4706e1d899e8628018970d05693654b2533ed"
FORMAL = dict(rounds=3, seconds=180, cycles=2, files=64, mib=24)
SMOKE = dict(rounds=1, seconds=1, cycles=1, files=4, mib=2)
TRIAL = dict(FORMAL, rounds=1, seconds=1)


def install(api, root, repo, output):
    source = root / "install_release.py"
    source.write_bytes(subprocess.check_output(["git", "-C", repo, "--no-replace-objects", "show",
                                               SERVER + ":tools/install_release.py"]))
    dest = root / "installed"
    metadata = runpy.run_path(str(source))["install"](output, dest)
    binary = dest / "seafile/bin/seaf-server"
    require(metadata["c_revision"] == api.REVISION and metadata["sha256"] == ARCHIVE
            and metadata["revision"] == SERVER
            and metadata["entries"]["seafile/bin/seaf-server"]["sha256"] == api.file_sha256(binary),
            "发行包版本或服务程序不符")
    return binary


def waits(db):
    if db is None:
        return {}
    raw = db._admin(b"SHOW GLOBAL STATUS WHERE Variable_name IN ('Innodb_row_lock_time','Innodb_row_lock_waits')")
    counters = {k.lower(): int(v) for k, v in (line.split() for line in raw.decode().splitlines())}
    require(counters.keys() == {"innodb_row_lock_time", "innodb_row_lock_waits"}, "缺少 InnoDB 锁等待统计")
    return counters


def settled(server, db, result):
    end = time.monotonic() + 45
    size = 4096 * (len(result["files"]) - int(result["warmup"] is None))
    if result["warmup"] is None:
        size += len(b"written after takeover\n")
    while True:
        rows = live.poll(server, db)
        branch = two.dav.target(rows, "Branch", two.REPO)
        require(branch[2:] == ["master", result["head"]], "同步分支不符")
        if ([r[2:] for r in rows["RepoSize"] if r[1] == two.REPO] == [[size, result["head"]]]
                and [r[2] for r in rows["RepoFileCount"] if r[1] == two.REPO] == [len(result["files"])]):
            return dict(head=result["head"], size=size, count=len(result["files"]))
        require(time.monotonic() < end, "统计未追上当前提交")
        time.sleep(.1)


def phase(api, image, backend, db, sql_dir, root, dest, factory, programs, consumers, profile, prior, devices):
    original = factory is None or prior is not None
    instance = (api.CServer if original else factory)(root, db)
    instance.web_env.update(ENABLE_NOTIFICATION_SERVER="true", INNER_NOTIFICATION_SERVER_URL=live.probe.URL)
    with instance as server:
        process = two.web.identify(api, server, backend, db, original, programs, two.web.config(backend, "internal"))
        require(programs["image"] == image, "消费者镜像不符")
        live.network(api, server.container_id, "none" if db is None else "container:" + db.container_id)
        two.cc.connect(api, server)
        scripts = [*live.SCRIPTS, "live_notifications_probe", "two_client_relay", "two_client_probe"]
        for script in [*(HERE / (n + ".py") for n in scripts), Path(api.__file__).with_name("c_identity.py")]:
            api.docker("cp", script, f"{server.container_id}:/tmp/{script.name}")
        with live.notification_db(api, server, db, sql_dir) as mysql:
            dependency = live.start_service(api, server, mysql, db is None)
            if prior is not None:
                api.docker("cp", "-", f"{server.container_id}:/tmp", data=devices)
            payload = dict(pid=process["pid"], backend=backend, profile=profile, before=prior)
            initial = waits(db)
            result = server.run(PROBE, payload, timeout=profile["seconds"] + 480)
            delta = {k: v - initial[k] for k, v in waits(db).items()}
            require(all(v >= 0 for v in delta.values()), "MySQL 统计回退")
            check_listeners(result, process["pid"], server.evidence["socket"])
            require(result["hub"]["backend"] == backend
                    and result["hub"]["pid"] == result["hub"]["peer_pid"] == result["pids"]["core"] == process["pid"]
                    and result["pids"].keys() == result["hwm_mib"].keys()
                    == {"core", "hub", "redis", "notify", *two.probe.ACTORS}
                    and result["client_sha256"] == two.web.CLIENT_SHA
                    and result["notification_sha256"] == consumers["notification_sha256"]
                    and set(result["desktops"]) == set(two.probe.ACTORS)
                    and all(row["sha256"] == consumers["desktop_sha256"] and row["requests"] and row["links"]
                            for row in result["desktops"].values()), "被测程序或消费者进程身份不符")
            result.update(stats=settled(server, db, result), locks=delta, notification_db=dependency,
                          process=dict(**process, binary=server.evidence["binary"], socket=server.evidence["socket"]))
            server.stop_and_export(dest)
            if prior is None:
                # 桌面私有设置只在内存中交给同一副本的接管容器。
                devices = subprocess.check_output(["docker", "cp", f"{server.container_id}:/tmp/two-clients", "-"],
                                                  timeout=90)
        if db is None:
            for path in dest.rglob("*.db"):
                with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
                    require(conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)], "SQLite 完整性异常")
        return result, devices


def check_listeners(row, pid, socket):
    require(row.get("listeners") == dict(pid=pid, socket=socket, http="127.0.0.1:8082",
                                         before=True, after=True), "负载前后监听归属不符")


def check_work(row, profile):
    # 独立重算每轮输入，归一化只涉及实际轮数差异，不跳过超出共同前缀的文件。
    count, expected, projected = profile["files"], {}, {}
    commits = {row["before"]}
    projections = set()
    for index, sample in enumerate([row["warmup"], *row["samples"]], -1):
        blob = shake_256(f"sqlite-release-load-web-{index}.bin".encode()).digest(profile["mib"] << 20)
        names = [f"sync-{index}-{k}.bin" for k in range(count)]
        batch = {name: sha256(shake_256(name.encode()).digest(4096)).hexdigest() for name in names}
        title, content = f"projected-{index}.txt", f"round {index}".encode()
        expected.update(batch)
        projected[title] = sha256(content).hexdigest()
        require(sample["web_sha256"] == sha256(blob).hexdigest()
                and sample["sync_sha256"] == sha256(json.dumps(batch, sort_keys=True).encode()).hexdigest()
                and sample["file_id"] == live.probe.file_id(content), "负载输入或文件摘要不符")
        require(sample["head"] not in commits, "同步提交未推进")
        commits.add(sample["head"])
        origin = sample["mapping"]["origin"]
        require(origin == sample["mapping"]["base"] and origin not in projections, "投影未收敛或未推进")
        projections.add(origin)
    del expected["sync--1-0.bin"]
    require(row["mapping"] == sample["mapping"] and row["files"] == expected and row["virtual"] == projected and row["head"] not in commits
            and row["stats"] == dict(head=row["head"], count=len(expected), size=len(expected) * 4096),
            "删除后的两个客户端、投影或分支统计不符")


def series(values):
    ordered = sorted(values)
    return {key: ordered[ceil(len(ordered) * q) - 1] for key, q in (("p50", .50), ("p95", .95), ("max", 1))}


def measures(row, profile):
    samples, observations = row["samples"], row["observations"]
    require(len(samples) >= profile["cycles"] and row["wall_seconds"] >= profile["seconds"]
            and observations and row["warmup"], "缺少预热、负载或采样")
    keys = ("web_upload_ms", "web_download_ms", "sync_batch_ms", "virtual_visible_ms", "virtual_convergence_ms",
            "web_upload_mib_per_s", "web_download_mib_per_s", "sync_batch_mib_per_s")
    require(all(isfinite(sample[key]) and sample[key] > 0 for sample in samples for key in keys),
            "传输或同步采样缺失")
    require(all(s["rss_mib"].keys() == row["hwm_mib"].keys()
                and all(isfinite(v) and v > 0 for v in s["rss_mib"].values()) for s in observations),
            "进程内存采样缺失")
    times = [s["seconds"] for s in observations]
    require(isfinite(row["wall_seconds"]) and isfinite(times[-1]) and 0 <= times[0] <= times[-1]
            and all(t < u for t, u in zip(times, times[1:])), "采样时间异常")
    require(all(0 < s["virtual_visible_ms"] <= s["virtual_convergence_ms"] - 50
                for s in [row["warmup"], *samples]), "投影缺少连续可见的观测间隔")
    result = {key: series(s[key] for s in samples) for key in keys}
    result["core_rss_mib"] = series(s["rss_mib"]["core"] for s in observations)
    result["runtime_rss_mib"] = series(sum(s["rss_mib"].values()) for s in observations)
    require(row["hwm_mib"].keys() == observations[-1]["rss_mib"].keys()
            and all(isfinite(x) and x > 0 for x in row["hwm_mib"].values()), "缺少进程峰值")
    result["core_hwm_mib"] = row["hwm_mib"]["core"]
    if row["locks"]:
        require(row["locks"].keys() == {"innodb_row_lock_time", "innodb_row_lock_waits"}
                and all(type(v) is int and v >= 0 for v in row["locks"].values())
                and not any("lock_ms" in s or "busy" in s for s in observations), "InnoDB 等待统计不符")
        result.update(row["locks"])
    else:
        probes = [s for s in observations if "lock_ms" in s]
        require(probes and all(isfinite(s["lock_ms"]) and s["lock_ms"] >= 0
                               and type(s["busy"]) is bool for s in probes), "SQLite 锁采样不符")
        result["sqlite_lock_ms"] = series(s["lock_ms"] for s in probes)
        result["sqlite_busy_rate"] = sum(s["busy"] for s in probes) / len(probes)
    return result


def run_copy(api, image, backend, root, dump, source, sql_dir, factory, programs, consumers, profile):
    with two.cc.sandbox(api, dump) as db, TemporaryDirectory(prefix="load-copy-") as tmp:
        current, saved, final = (Path(tmp).resolve() / n for n in ("input", "load", "handoff"))
        shutil.copytree(root, current)
        saved.mkdir()
        final.mkdir()
        uuid = two.dav.base.restore(api, db, dump, source)
        require(db is None or uuid != source["mysql_uuid"], "复用了造数实例")
        rows, rest, counters = two.sql.stopped(api, current, db)
        storage = two.data.storage(api, current)
        require(storage == source["storage"] and not rows["RepoUserToken"], "初始快照不符")
        first, devices = phase(api, image, backend, db, sql_dir, current, saved, factory, programs, consumers,
                               profile, None, None)
        check_work(first, profile)
        prior = {k: first[k] for k in ("head", "files", "virtual")}
        prior["cycles"] = len(first["samples"])
        last, _ = phase(api, image, backend, db, sql_dir, saved, final, None, programs, consumers,
                        profile, prior, devices)
        require(last["before"] == first["head"] != last["head"]
                and last["files"] == {**first["files"], "after.txt": sha256(b"written after takeover\n").hexdigest()}
                and last["mapping"] == first["mapping"] and last["virtual"] == first["virtual"], "接管续写丢失已确认文件")
        return dict(input_sha256=api.digest([rows, rest, counters, storage]), mysql_uuid=uuid, load=first,
                    handoff=last, metrics=measures(first, profile))


def compare(copies):
    reference = copies[0]
    count = min(len(c["load"]["samples"]) for c in copies)

    def signature(item):
        row = item["load"]
        samples = [row["warmup"], *row["samples"][:count]]
        # OrbStack 会按宿主可用空间动态调整 overlay 的 f_blocks。保留每份容量观测。
        platform = {key: val for key, val in row["system"].items() if key != "total_bytes"}
        return dict(input=item["input_sha256"], before=row["before"], platform=platform,
                    cycles=[{k: s[k] for k in ("web_sha256", "sync_sha256", "file_id")} for s in samples])

    expected = signature(reference)
    for item in copies[1:]:
        current = signature(item)
        for key, value in expected.items():
            require(current[key] == value, f"同端各副本的 {key} 不一致")
    ids = [item[name]["process"]["container"] for item in copies for name in ("load", "handoff")]
    require(len(ids) == len(set(ids)), "核心容器被复用")
    if reference["mysql_uuid"]:
        require(len({item["mysql_uuid"] for item in copies}) == len(copies), "复用 MySQL 实例")
    return count


def summarize_rounds(rounds, profile):
    # 同轮两份 C 为一组。三轮的中位数同候选三轮的中位数比较，保留各轮及原始采样。
    require(len(rounds) == profile["rounds"], "轮数不符")
    # 每轮的样本、机器与进程独立性也要跨轮核对，容量观测仍单独保留。
    all_copies = [copy for row in rounds for copy in row["copies"]]
    require(all_copies and len({bool(c["mysql_uuid"]) for c in all_copies}) == 1
            and all(bool(c["mysql_uuid"]) == bool(c["load"]["locks"]) for c in all_copies),
            "数据库和锁统计类型不一致")
    compare(all_copies)
    rows = []
    for row in rounds:
        copies = row["copies"]
        require([x["label"] for x in copies] == ["C1", "C2", "Rust"]
                and compare(copies) == row["matched"], "缺少双原版与候选对照")
        values = []
        for item in copies:
            metrics = measures(item["load"], profile)
            require(metrics == item["metrics"], "采样摘要不符")
            flat = {}
            for name, value in metrics.items():
                if isinstance(value, dict):
                    flat.update({f"{name}.{key}": v for key, v in value.items()})
                else:
                    flat[name] = value
            values.append(flat)
        require(all(v.keys() == values[0].keys() for v in values), "同轮指标集合不同")
        rows.append({k: ((values[0][k] + values[1][k]) / 2, values[2][k]) for k in values[0]})
    result = {}
    for k in rows[0]:
        ref, rust = (series(r[k][index] for r in rows)["p50"] for index in (0, 1))
        result[k] = dict(c=ref, rust=rust, difference=rust - ref, ratio=rust / ref if ref else None)
    return result


def save(path, data):
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(data, ensure_ascii=False, sort_keys=True) + "\n")
    tmp.replace(path)


def inputs():
    # 不允许一次长跑中途换掉容器脚本或启动器。
    repo = HERE.parent
    files = sorted([*HERE.glob("*.py"), *(repo / "environments/rust").glob("*.py")])
    return {str(path.relative_to(repo)): sha256(path.read_bytes()).hexdigest() for path in files}


def run(args, report):
    server = args.server_repo.resolve()
    image = build.checked_image()
    consumers = build.artifacts(image)
    results = report["results"]
    profile = report["profile"]
    report.update(image=image, consumers=consumers, baseline=hub.LIVE_BASELINE,
                  seahub=hub.build.HUB, desktop=build.CLIENT)
    with TemporaryDirectory(prefix="load-api-") as folder, hub.baseline(
            server, Path(folder), image, live_download=True) as (api, sql_dir):
        binary = install(api, Path(folder), server, args.output)
        read_server = runpy.run_path(str(hub.RUNTIME / "read_server.py"))["ReadServer"]

        def candidate(path, db):
            mysql = {"mysql_id": db.container_id, "mysql_env": db.env} if db is not None else {}
            return read_server(path, binary, image, **mysql)

        report.update(c_revision=api.REVISION, binary=api.file_sha256(binary))
        backends = ("sqlite", "mysql") if args.backend == "both" else (args.backend,)
        for backend in backends:
            with TemporaryDirectory(prefix="load-seed-") as tmp:
                root = Path(tmp)
                dump, source = two.data.prepare(api, backend, root, "granted", sql_dir, record_uuid=True)
                source.update(snapshot="granted", v2_manifest=two.data.MANIFEST,
                              storage=two.data.storage(api, root), repo=two.REPO)
                if backend == "mysql":
                    two.sql.first.TABLES["LastGCID"] = "repo_id,SHA2(client_id,256),gc_id"
                else:
                    two.sql.first.TABLES.pop("LastGCID", None)
                programs, rounds = {}, []
                results[backend] = dict(programs=programs, rounds=rounds)
                for index in range(profile["rounds"]):
                    copies = []
                    row = dict(copies=copies)
                    rounds.append(row)
                    for label, factory in (("C1", None), ("C2", None), ("Rust", candidate)):
                        print(backend, index + 1, label, flush=True)
                        item = run_copy(api, image, backend, root, dump, source, sql_dir, factory,
                                        programs, consumers, profile)
                        copies.append(dict(label=label, **item))
                        save(args.report, report)
                        if len(copies) >= 2:
                            row["matched"] = compare(copies)
                    require(programs["candidate"] == report["binary"], "未使用安装的发行包")
                results[backend]["comparison"] = summarize_rounds(rounds, profile)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-repo", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--backend", choices=("sqlite", "mysql", "both"), default="both")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--smoke", action="store_true")
    mode.add_argument("--trial", action="store_true", help="使用正式文件大小与数量，仅调试两个循环")
    args = parser.parse_args()
    if args.report.exists() or args.report.with_suffix(".partial").exists():
        parser.error("需提供新报告路径")
    report = dict(package=ARCHIVE, revision=SERVER, validators=inputs(),
                  profile=SMOKE if args.smoke else TRIAL if args.trial else FORMAL,
                  smoke=args.smoke, trial=args.trial, complete=False, results={})
    save(args.report, report)
    try:
        run(args, report)
        require(report["validators"] == inputs(), "运行期间测试输入发生变化")
        require(sha256((args.output / "seafile-server-rust.tar.gz").read_bytes()).hexdigest() == ARCHIVE,
                "负载期间候选归档改变")
        report["complete"] = not (args.smoke or args.trial) and args.backend == "both"
        report["verified"] = True
    finally:
        save(args.report, report)


if __name__ == "__main__":
    main()
