# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""在独立的 v2 停写副本中验证真实 SeafDAV 写入、重启和 C 接管。"""

from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
PROBE = HERE / "seafdav_probe.py"
probe = SimpleNamespace(**runpy.run_path(str(PROBE)))
hub = SimpleNamespace(**runpy.run_path(str(HERE / "seahub_fixture.py")))
dav = SimpleNamespace(**runpy.run_path(str(hub.RUNTIME / "build_seafdav.py")))
base = SimpleNamespace(**runpy.run_path(str(HERE / "zip_tasks_fixture.py")))
objects, web = base.objects, base.web
sql, target, v1 = objects.sql, objects.target, objects.v1
share, data, cc, require = hub.share, hub.data, hub.cc, hub.require
REPO = probe.REPO


@contextmanager
def step(name):
    """只转述固定校验诊断，不回显 subprocess 的命令、输入或响应。"""
    try:
        yield
    except subprocess.TimeoutExpired as exc:
        raise ValueError(f"{name} 超时（{exc.timeout} 秒）") from None
    except (subprocess.SubprocessError, OSError, LookupError, TypeError, json.JSONDecodeError) as exc:
        raise ValueError(f"{name} 失败，{type(exc).__name__}") from None
    except (ValueError, RuntimeError) as exc:
        raise ValueError(f"{name} {exc}") from None


def verify(payload, result, head):
    phase = payload["phase"]
    require(result.keys() == {"pid", "backend", "phase", "dav_pid", "worker_pid", "peer_pid", "port", "client",
                              "client_sha256", "python", "before", "after", "window", "cases", "core_port"}
            and result["backend"] == payload["backend"] and result["phase"] == phase
            and result["pid"] == result["peer_pid"] == payload["pid"]
            and len({result[k] for k in ("pid", "dav_pid", "worker_pid")}) == 3
            and all(type(result[k]) is int and result[k] > 0 for k in ("pid", "peer_pid", "dav_pid", "worker_pid"))
            and result["client"] == share.CLIENT and result["client_sha256"] == web.CLIENT_SHA
            and result["port"] == probe.PORT == 8080 and result["core_port"] == 8082
            and result["python"] == "3.10.12", "SeafDAV 进程或客户端身份不符")
    require(result["before"] == head and re.fullmatch("[a-f0-9]{40}", result["after"])
            and (result["after"] == head) == (phase == "verify"), "SeafDAV 读写分支不符")
    start, end = result["window"]
    sql.in_window(start, (start, end))
    require(result["cases"] and result["cases"] == probe.expected_cases(phase), "SeafDAV 请求或读回结果不符")


def seed_history(root, rows):
    branch = target(rows, "Branch", REPO)
    require(branch[2] == "master" and target(rows, "RepoHead", REPO)[2] == "master"
            and target(rows, "RepoOwner", REPO)[2] == share.OWNER
            and target(rows, "SharedRepo", REPO)[2:] == [share.OWNER, share.READER, "r"]
            and all(r[1] != REPO for k in ("RepoSize", "RepoFileCount") for r in rows[k]),
            "v2 个人库、只读分享或初始统计不符")
    history = v1.History(REPO)
    initial = objects.commit(root, REPO, branch[3])
    require(initial["parent_id"] is None and initial["root_id"] == v1.ZERO
            and initial["repo_name"] == "personal" and initial["creator_name"] == share.OWNER,
            "v2 个人库初始提交不符")
    history.store("commits", json.dumps(initial).encode())
    history.commits.append(initial)
    return history, history.verify(root)


def append(root, history, head, body, window):
    """只采用实测秒值，其余目录项、块、父链与提交均从场景输入重建。"""
    actual = objects.commit(root, REPO, head)
    entry, = json.loads(objects.object_data(root, REPO, "fs", actual["root_id"]))["dirents"]
    mtime = sql.in_window(entry["mtime"], window)
    stamp = sql.in_window(actual["ctime"], window)
    require(mtime <= stamp and (len(history.commits) == 1 or history.commits[-1]["ctime"] <= mtime),
            "提交或目录项时间顺序不符")
    oid = v1.ZERO
    if body:
        history.store("blocks", body)
        oid = history.store("fs", v1.fs_bytes(v1.file_object(body)))
    history.entries = [{"name": probe.NAME, "id": oid, "mode": 0o100644, "size": len(body),
                        "modifier": share.OWNER, "mtime": mtime}]
    action = "Modified" if body else "Added"
    expected = history.commits[-1].copy()
    expected.update(root_id=history.directory(history.entries), parent_id=history.head,
                    description=f'{action} "{probe.NAME}"', ctime=stamp)
    expected["commit_id"] = v1.commit_id(json.dumps(expected).encode())
    require(actual == expected, "提交、分支父链或目录对象不符")
    history.store("commits", json.dumps(expected, ensure_ascii=False).encode())
    history.commits.append(expected)


def commit_summary(history):
    commit = history.commits[-1]
    return {"head": history.head, "parent": commit["parent_id"], "root": commit["root_id"],
            "ctime": commit["ctime"], "mtime": history.entries[0]["mtime"]}


def check_storage(root, history, other, result):
    phase, head, window = result["phase"], result["after"], result["window"]
    summary = {"before": result["before"], "window": window}
    if phase == "first":
        # 原版 DAV 对新资源先 post_empty_file，再 put_file，两次发布缺一不可。
        empty = objects.commit(root, REPO, head)["parent_id"]
        require(empty and empty != history.head, "缺少首次写入的空文件提交")
        append(root, history, empty, b"", window)
        summary["empty"] = commit_summary(history)
    if phase != "verify":
        append(root, history, head, probe.content(phase), window)
    require(history.head == head, "停服后的历史与实际 master 不符")
    history.verify(root, other)
    return {**summary, **commit_summary(history)}


def check_database(previous, counters, history, phase):
    if phase == "verify":
        return previous
    rows = previous
    if phase == "first":
        rows = deepcopy(previous)
        sql.insert(rows, counters, "RepoSize", REPO, history.size, history.head)
        sql.insert(rows, counters, "RepoFileCount", REPO, 1)
    return sql.first.published(rows, history)


def wait_stats(server, db, result):
    """异步统计应在当前核心停服前追上分支。停写后再核对全库和主键。"""
    end = time.monotonic() + 30
    head, size = result["after"], len(probe.content(result["phase"]))
    while True:
        rows = objects.poll(server, db)
        require(target(rows, "Branch", REPO)[2:] == ["master", head], "核心业务库与 DAV 分支不一致")
        if ([r[2:] for r in rows["RepoSize"] if r[1] == REPO] == [[size, head]]
                and [r[2] for r in rows["RepoFileCount"] if r[1] == REPO] == [1]):
            return rows
        require(time.monotonic() < end, "SeafDAV 写入统计未收敛")
        time.sleep(.1)


def run_phase(api, backend, image, db, current, dest, rows, phase, factory, programs):
    original = factory is None or phase in ("handoff", "verify")
    with (api.CServer if original else factory)(current, db) as server:
        process = web.identify(api, server, backend, db, original, programs, web.config(backend, "internal"))
        programs["config"] = server.evidence["config"]
        require(programs["image"] == image, "SeafDAV 测试镜像不符")
        cc.connect(api, server)
        for script in (HERE / "ccnet_probe.py", hub.PROBE, Path(api.__file__).with_name("c_identity.py")):
            api.docker("cp", script, f"{server.container_id}:/tmp/{script.name}")
        require(objects.poll(server, db) == rows, "启动前后业务行不符")
        payload = {"pid": process["pid"], "backend": backend, "phase": phase}
        result = server.run(PROBE, payload, timeout=120)
        verify(payload, result, target(rows, "Branch", REPO)[3])
        process.update(phase=phase, binary=server.evidence["binary"], socket=server.evidence["socket"],
                       dav_port=result["port"], core_port=result["core_port"],
                       **{k: result[k] for k in ("peer_pid", "dav_pid", "worker_pid", "python")})
        settled = wait_stats(server, db, result)
        server.stop_and_export(dest)
    return result, process, settled


def run_copy(api, backend, image, root, dump, source, factory, programs):
    with cc.sandbox(api, dump) as db, TemporaryDirectory(prefix="dav-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        uuid = base.restore(api, db, dump, source)
        require(db is None or uuid != source["mysql_uuid"], "复用了 MySQL 造数实例")
        rows, rest, counters = sql.stopped(api, current, db)
        storage = data.storage(api, current)
        require(storage == source["storage"], "未还原 v2 存储副本")
        history, other = seed_history(current, rows)
        report = {"input_sha256": api.digest([rows, rest, counters, storage]), "mysql_uuid": uuid,
                  "cases": [], "processes": [], "phases": {}}
        for phase in probe.PHASES:
            with step(phase):
                dest = Path(tmp) / phase
                dest.mkdir()
                result, process, settled = run_phase(
                    api, backend, image, db, current, dest, rows, phase, factory, programs)
                summary = check_storage(dest, history, other, result)
                rows = check_database(rows, counters, history, phase)
                require(settled == rows and sql.stopped(api, dest, db) == (rows, rest, counters),
                        "业务表、模式、统计或自增计数有额外变化")
                previous, storage = storage, data.storage(api, dest)
                require(phase != "verify" or storage == previous, "只读复查改变了存储对象")
                report["processes"].append(process)
                report["cases"].extend({**c, "name": phase + "-" + c["name"], "phase": phase}
                                       for c in result["cases"])
                report["phases"][phase] = {
                    **summary, "oid": history.entries[0]["id"], "size": history.size,
                    "count": len(history.entries), "storage": storage,
                    "database_sha256": api.digest([rows, rest, counters]),
                }
            current = dest
        return report


def run(api, backend, image, candidate=None, *, sql_dir=None):
    require(backend in ("sqlite", "mysql") and api.REVISION == hub.build.C == share.REVISION,
            "服务端提交或后端不符")
    require(probe.PHASES == ("first", "restart", "handoff", "verify"), "SeafDAV 阶段不完整")
    programs = {}
    with TemporaryDirectory(prefix="dav-v2-") as tmp:
        root = Path(tmp)
        with step(f"{backend} v2 造数"):
            dump, source = data.prepare(api, backend, root, "granted", sql_dir, record_uuid=True)
            source.update(snapshot="granted", v2_manifest=data.MANIFEST, storage=data.storage(api, root), repo=REPO)
        seed = {"backend": backend, "container": None}
        copies = []
        factories = [("C1", None), ("C2", None)]
        if candidate is not None:
            factories.append(("candidate", candidate))
        for name, factory in factories:
            with step(f"{backend} {name}"):
                copies.append(run_copy(api, backend, image, root, dump, source, factory, programs))
                if len(copies) >= 2:
                    with step("副本对照"):
                        digest = cc.compare(api, copies, seed)
    return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": api.REVISION,
            "seafdav": dav.DAV, "seafobj": dav.OBJ, "dav_requirements": dav.LOCK,
            "client": share.CLIENT, "client_sha256": web.CLIENT_SHA, "programs": programs, "source": source,
            "calls": len(copies[0]["cases"]), "cases": copies[0]["cases"], "sha256": digest,
            "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}


def main(argv=None):
    hub.run_live_suite(argv, __doc__, "seafdav", run, hub.baseline, image_provider=dav.checked_image)


if __name__ == "__main__":
    try:
        main()
    except subprocess.SubprocessError:
        sys.exit("SeafDAV 隔离实例或探针异常")
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"SeafDAV 实测失败，{exc}")
