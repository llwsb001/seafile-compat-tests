"""按块上传、进度、分片、重启与原版接管。两份锁定原版自比后再执行候选。"""

import argparse
import hashlib
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
plans = SimpleNamespace(**runpy.run_path(str(HERE / "blocks_resume_plan.py")))
state = SimpleNamespace(**runpy.run_path(str(HERE / "blocks_resume_state.py")))
form, PHASES, require = state.form, plans.PHASES, plans.require
web = form.web


def batches(steps):
    """每次写请求和偏移查询都有独立检查点，包括非法偏移和中断。"""
    batch = []
    for step in steps:
        batch.append(step)
        if step.get("http", {}).get("method") == "POST" or step.get("rpc", [None])[0] in (plans.SYNC, plans.OFFSET):
            yield batch
            batch = []
    if batch:
        yield batch


def replay_batch(api, server, db, proc, batch, view, relay, result):
    name = batch[-1]["name"]
    try:
        report = form.probe(server, proc, batch, view.symbols, view.files, relay,
                            script=HERE / "blocks_resume_probe.py")
        for key in ("issued", "http", "events", "polls"):
            require(not result[key].keys() & report[key].keys(), f"{key} 出现重复批次记录")
            result[key].update(report[key])
        view.apply(api, server, db, batch, report, result)
        return report["cases"]
    except subprocess.CalledProcessError:
        raise ValueError(f"{name} 所在批次的容器调用失败") from None
    except (TimeoutError, ValueError) as exc:
        raise type(exc)(f"{name} 所在批次未通过，{exc}") from exc


def run_copy(api, backend, seed, factory, programs, spec):
    with TemporaryDirectory(prefix="blocks-resume-copy-") as tmp, form.cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        uuid = form.base.restore(api, db, seed.snapshot, seed.source)
        storage, database = form.data.storage(api, current), form.share.database(api, current, db)
        require(storage == seed.source["storage"] and database == seed.source["database_sha256"]
                and (db is None or uuid != seed.source["mysql_uuid"]), "未独立还原原版建库快照")
        view = state.State(api, current, db, seed)
        result = {"input_sha256": api.digest([database, storage]), "mysql_uuid": uuid, "processes": [], "cases": [],
                  "issued": {}, "http": {}, "writes": {}, "events": {}, "polls": {}, "stat_polls": {},
                  "disk": {}, "started": {}, "stopped": {}}
        relay = {}
        for phase in PHASES:
            make = None if phase == "after_c_handoff" else factory
            after = Path(tmp) / phase
            after.mkdir()
            with (make or api.CServer)(current, db) as server:
                proc = web.identify(api, server, backend, db, make is None, programs, web.config(backend, "internal"))
                result["processes"].append(proc)
                form.connect(api, server)
                for script in ("multipart_probe.py", "blocks_resume_http.py"):
                    api.docker("cp", HERE / script, f"{server.container_id}:/tmp/{script}")
                start = view.observe(server, restart=phase != "steps")
                view.check_disk(start)
                result["started"][phase] = start
                for batch in batches(spec[phase]):
                    cases = replay_batch(api, server, db, proc, batch, view, relay, result)
                    result["cases"].extend({**case, "phase": phase} for case in cases)
                server.stop_and_export(after)
                if db is not None:
                    # MySQL 的基础运行器只导出对象。已停止的同一个容器还必须交出未完成分片。
                    api.docker("cp", f"{server.container_id}:{state.files.DATA}/httptemp", after / "seafile-data/httptemp")
            result["stopped"][phase] = view.export(api, after, db, result["issued"])
            current = after
        return result


def check_trace(api, spec, result):
    form.check_calls(api, spec, result, 64)
    expected = {"first-chunk-new-mtime": [(200, 197, 394)],
                "progress-interrupted": [(200, 1162, 2324), (400, None, None), (200, 1162, 2324), (200, 1743, 2324)]}
    observations = {c["name"]: [(t["status"], t.get("uploaded"), t.get("length")) for t in c["progress"]]
                    for c in result["cases"] if "progress" in c}
    require(observations == expected, "活跃进度字节数、重复进度 ID 或后续计数不符")
    silent = {c["name"] for c in result["cases"] if c.get("silent") and c["status"] is None}
    require(silent == {"options-" + s for s in ("upload-raw-blks-api", "upload-blks-api", "update-blks-api")}
            and all(result["http"][name]["observation_ns"] >= 1_000_000_000
                    or result["http"][name]["wire_sha256"] != hashlib.sha256(b"").hexdigest() for name in silent),
            "按块预检无响应或 405 实测窗口不完整")
    require([len(spec[p]) for p in PHASES] == [36, 17, 11] and sum(c["frozen"] for c in result["cases"]) == 39,
            "原始步骤或重启边界变化")
    require(result["disk"].keys() == result["stat_polls"].keys() ==
            {batch[-1]["name"] for phase in PHASES for batch in batches(spec[phase])}, "数据库或存储检查点不全")
    stopped = result["stopped"]
    for phase, next_phase in zip(PHASES[:2], PHASES[1:], strict=True):
        last = result["disk"][spec[phase][-1]["name"]]
        require(last == result["started"][next_phase] and last["temp"] == stopped[phase]["temp"]
                and len(last["temp"]) == 1, "重启或切换时分片、属性或原始块与停服前不同")
    final = stopped[PHASES[-1]]
    require(not result["started"]["steps"]["temp"] and not final["temp"]
            and len(result["writes"]) == 7 and final["commits"] == 8 and final["size"] == 20036 and final["count"] == 5
            and final["head"] == result["writes"]["c-handoff-finish"]["head"]
            and result["writes"]["c-handoff-finish"]["parent"] == stopped["after_restart"]["head"],
            "文件数、总大小、临时文件或原版接管续写不符")


def run(api, backend, candidate=None, *, sql_dir=None):
    return form.compare_uploads(api, backend, candidate, sql_dir, plans.plan(), run_copy, check_trace,
                                scenario={"v7_blocks": plans.BLOCKS, "v7_history": plans.HISTORY})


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
        sys.exit(f"按块上传与断点续传双 C 自比未通过，{exc}")
