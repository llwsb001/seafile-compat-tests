"""用同一停服快照对照两份原版和可选候选的进程内事件队列。"""

from collections import defaultdict, deque
import hashlib
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
share = SimpleNamespace(**runpy.run_path(str(HERE / "share_read_fixture.py")))
cc, data, require = share.cc, share.data, share.require
REVISION, PHASES = share.REVISION, share.PHASES
CLIENT_SHA = "a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52"
REQUESTS = "566762e093f5f6efe69b4556ae1e696ae90c6f4f8760c8b3b19609aeeb311071"
RESPONSES = "90f34b17691c757127a5330a84a854062ded1fa61b0211c14f0ef22d721476b8"
PROFILE = "process-local-fifo"
PUBLISH, POP = "publish_event", "pop_event"


def plan():
    frozen = cc.frozen("v5/events.json", REQUESTS)["profiles"]
    expected = cc.frozen("v5/events.expected.json", RESPONSES)
    require(frozen.keys() == expected.keys() == {PROFILE}, "冻结场景不符")
    item = frozen[PROFILE]
    require(item["snapshot"] == "permissions", "需要 v2 授权快照")
    result = {}
    for phase in PHASES[:2]:
        result[phase] = []
        for step, reply in zip(item[phase], expected[PROFILE][phase], strict=True):
            require(step["name"] == reply["name"] and step.get("raw_only", False) == (reply["python"] is None),
                    "冻结步骤或原版解码范围不符")
            result[phase].append({**cc.substitute(step, item["symbols"]), "expected": reply})

    channel = item["symbols"]["events"]
    message = "C 接管后发布\n☁"

    def extra(name, request, value):
        reply = {"ret": value}
        return {"name": name, "request": request, "expected": {"raw": reply, "python": reply}}

    result["after_c_handoff"] = [
        extra("c-starts-empty", [POP, channel], None),
        extra("c-publish", [PUBLISH, channel, message], 0),
        {**extra("c-consume", [POP, channel], {"content": message, "ctime": "<unix-seconds>"}),
         "time_fields": ["ctime"]},
        extra("c-drained", [POP, channel], None),
        extra("c-leave-pending", [PUBLISH, channel, "待丢弃"], 0),
    ]
    result["verify"] = [extra("c-restart-discards-pending", [POP, channel], None)]
    require(tuple(map(len, result.values())) == (22, 3, 5, 1), "缺少事件步骤、重启或接管")
    return result


def check_step(api, step, result, pending):
    name, request, expected = step["name"], step["request"], step["expected"]
    case = result["case"]
    require(case["method"] == request[0] and case["request"] == api.digest(request), f"{name} 实际请求不符")
    decoded = None if step.get("raw_only") else api.digest(expected["python"])
    require(case["json"] == api.digest(expected["raw"]) and case["decoded"] == decoded
            and case["error"] == expected["raw"].get("err_code"), f"{name} 原始响应或解码不符")
    begin, end = result["window"]
    require(type(begin) is type(end) is int and 0 < begin <= end, f"{name} 调用时间窗不符")
    stamp = result["ctime"]
    if step.get("time_fields"):
        queue = pending[request[1]]
        require(queue and step["time_fields"] == ["ctime"] and type(stamp) is int, f"{name} 未对应到已发布消息")
        message, start, finish = queue.popleft()
        require(expected["raw"]["ret"]["content"] == message and start <= stamp <= finish <= begin,
                f"{name} FIFO、消息内容或发布时间不符")
        if name == "pop-first-event":
            require(finish < begin, "未分开发布与消费的秒值")
    else:
        require(stamp is None and case["raw"] == result["original_sha256"], f"{name} 原文被意外替换")
        if case["error"] is None:
            if request[0] == PUBLISH:
                pending[request[1]].append((request[2], begin, end))
            else:
                require(request[0] == POP and not pending[request[1]], f"{name} 尚有未消费消息")
    return {"name": name, **case}


def execute(api, server, db, steps, config_sha, database, storage):
    cc.connect(api, server)
    api.docker("cp", HERE / "ccnet_probe.py", f"{server.container_id}:/tmp/ccnet_probe.py")
    cases, observations = [], []
    pending = defaultdict(deque)
    sqlite = None
    pid = server.evidence["pid"]
    for step in steps:
        if step["name"] == "pop-first-event":
            # 明确跨过秒边界，避免把消费时间当作发布时间仍能通过。
            time.sleep(1.05)
        result = server.run(HERE / "event_queue_probe.py", {
            "pid": pid, "client_sha256": CLIENT_SHA, "config_sha256": config_sha,
            "request": step["request"], "raw_only": step.get("raw_only", False),
            "timed": bool(step.get("time_fields")), "paths": data.PATHS if db is None else {},
        })
        require(result["peer"] == pid and result["storage"] == storage["sha256"], "实际对端或存储对象不符")
        if db is None:
            # 容器和宿主的 SQLite 版本可能不同。各自按完整逻辑导出检查变化。
            sqlite = sqlite or result["sqlite"]
            require(sqlite and result["sqlite"] == sqlite, "进程内 SQLite 数据变化")
        else:
            require(hashlib.sha256(db.snapshot()).hexdigest() == database, "MySQL 数据变化")
        cases.append(check_step(api, step, result, pending))
        observations.append({key: result[key] for key in ("peer", "original_sha256", "window", "ctime")})
    return cases, observations


def run_copy(api, backend, root, snapshot, source, phases, factory, programs):
    with TemporaryDirectory(prefix="event-queue-copy-") as tmp, cc.sandbox(api, snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        instance = {"processes": [], "cases": []}
        if db is not None:
            require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == source["mysql_image"],
                    "MySQL 镜像不符")
            db.restore(snapshot)
            uuid = db.query("SELECT @@server_uuid")
            require(uuid and db.container_id, "缺少独立 MySQL 实例标识")
            instance.update(mysql_container=db.container_id, mysql_uuid=uuid)
        database, storage = share.database(api, current, db), data.storage(api, current)
        instance["input_sha256"] = api.digest([database, storage])
        config = (f"[database]\ntype={backend}\ncreate_tables=false\n"
                  "[fileserver]\nhost=127.0.0.1\nport=8082\nuse_go_fileserver=false\n")
        config_sha = hashlib.sha256(config.encode()).hexdigest()
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db) as server:
                ev = server.evidence
                require(ev["config"] == config and type(ev["pid"]) is int and ev["pid"] > 0, "配置或进程号不符")
                process = share.identify(api, server, backend, db, original, programs)
                require(api.docker("inspect", "--format", "{{.Image}}", server.container_id) == ev["image"],
                        "实际服务镜像不符")
                cases, evidence = execute(api, server, db, phases[phase], config_sha, database, storage)
                require([c["name"] for c in cases] == [s["name"] for s in phases[phase]] and cases,
                        f"{phase} 缺少事件步骤")
                server.stop_and_export(after)
            require(share.database(api, after, db) == database and data.storage(api, after) == storage,
                    f"{phase} 停服后数据库或存储对象变化")
            if db is not None:
                require(db.query("SELECT @@server_uuid") == instance["mysql_uuid"]
                        and db.container_id == instance["mysql_container"], "阶段间 MySQL 实例不同")
            process.update(phase=phase, binary=ev["binary"], socket=ev["socket"], image=ev["image"],
                           backend=backend, client=ev["client"], config_sha256=config_sha, calls=len(cases),
                           database_sha256=database, storage_sha256=storage["sha256"], observations=evidence)
            instance["processes"].append(process)
            instance["cases"].extend({**case, "phase": phase} for case in cases)
            current = after
        return instance


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == REVISION and backend in ("sqlite", "mysql"), "原版提交或后端不符")
    phases, programs = plan(), {}
    with TemporaryDirectory(prefix="event-queue-v2-") as tmp:
        root = Path(tmp)
        snapshot, source = data.prepare(replay, backend, root, "granted", sql_dir)
        seed = {"backend": backend, "container": None}
        copies = [run_copy(replay, backend, root, snapshot, source, phases, None, programs) for _ in range(2)]
        digest = cc.compare(replay, copies, seed)
        if candidate is not None:
            copies.append(run_copy(replay, backend, root, snapshot, source, phases, candidate, programs))
            cc.compare(replay, copies, seed)
        if backend == "mysql":
            require(len({r["mysql_container"] for r in copies}) == len(copies), "复用了 MySQL 容器")
        cases = copies[0]["cases"]
        profile = {
            "sha256": digest, "cases": cases, "calls": len(cases),
            "frozen_calls": sum(c["phase"] in PHASES[:2] for c in cases),
            "instances": [{k: v for k, v in r.items() if k != "cases"} for r in copies],
        }
        return {
            "backend": backend, "candidate_checked": candidate is not None, "c_revision": REVISION,
            "client": share.CLIENT, "client_sha256": CLIENT_SHA, "source": source, "programs": programs,
            "profiles": {PROFILE: profile}, "storage": data.storage(replay, root),
            "calls": len(cases), "frozen_calls": profile["frozen_calls"],
        }
