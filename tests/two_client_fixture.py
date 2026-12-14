# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""两套真实桌面在隔离的 v2 副本内同步，验证原版接管和续写。"""

from collections import Counter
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
PROBE = HERE / "two_client_probe.py"
probe = SimpleNamespace(**runpy.run_path(str(PROBE)))
live = SimpleNamespace(**runpy.run_path(str(HERE / "live_notifications_fixture.py")))
hub, cc, data, web, sql, dav = live.hub, live.cc, live.data, live.web, live.sql, live.dav
build, require, REPO = live.build, live.require, probe.REPO


def verify(payload, result, consumers):
    pids = [result["pid"], result["notification_pid"]]
    first = payload["phase"] == "first"
    require(result.keys() == {"backend", "pid", "phase", "peer_pid", "notification_pid", "notification_sha256",
                              "client", "client_sha256", "python", "window", "before", "after", "events",
                              "desktops", "issued"} and all(result[key] == value for key, value in payload.items())
            and result["peer_pid"] == result["pid"] and result["client"] == dav.share.CLIENT
            and result["client_sha256"] == web.CLIENT_SHA and result["python"] == "3.10.12"
            and result["notification_sha256"] == consumers["notification_sha256"]
            and result["desktops"].keys() == result["issued"].keys() == set(probe.ACTORS)
            and len(set(result["issued"].values())) == 2
            and all(re.fullmatch("[0-9a-f]{64}", s) for s in result["issued"].values()),
            "核心、原版客户端、通知服务或授权不符")
    sql.in_window(result["window"][0], result["window"])
    for i, actor in enumerate(probe.ACTORS):
        desktop = result["desktops"][actor]
        pids.append(desktop["pid"])
        require(desktop.keys() == {"device", "root", "port", "pid", "sha256", "requests", "links"}
                and desktop["device"] == probe.device(actor) and desktop["root"] == str(probe.ROOT / actor)
                and desktop["port"] == 18081 + i and desktop["sha256"] == consumers["desktop_sha256"],
                "桌面配置、进程或数据归属错误")
        links = desktop["links"]
        require(len(links) == (2 if first else 1) and len({link["port"] for link in links}) == len(links)
                and all(link.keys() == {"port", "subscriptions", "updates"} and 0 < link["port"] < 65536
                        and link["subscriptions"] == 1 for link in links)
                and links[-1]["updates"] == [result["after"]] and (not first or not links[0]["updates"]),
                "桌面断开、重连、订阅或实际通知不符")
        check_requests(desktop["requests"], actor, first)
    require(len(set(pids)) == 4 and all(type(pid) is int and pid > 0 for pid in pids), "服务和桌面进程未独立")


def check_requests(requests, actor, first):
    """轮询次数可变，逐条保留。上传、下载、克隆及撤权按具体操作和次数核验。"""
    actual = Counter()
    for port, method, route, status in requests:
        require(type(port) is int and 0 < port < 65536, "客户端连接端口不符")
        if (method, route) in (("GET", "commit/HEAD"), ("POST", "head-commits-multi")):
            require(status == 200, "轮询失败")
            continue
        actual[method, route, status] += 1
    owner = actor == "owner"
    upload = (3 if owner else 2) if first else 0
    download = (3 if owner else 4) if first else int(owner)
    blocks = (2 if owner else 4) if first else int(owner)
    expected = Counter({("GET", "protocol-version", 200): 2 if first else 1,
                        ("GET", "ping", 200): 1, ("GET", "jwt-token", 200): 1,
                        ("GET", "block", 200): blocks, ("POST", "pack-fs", 200): download - int(first)})
    for route in ("download", "commit", "fs-id-list"):
        expected["GET", route, 200] = download
    for method, routes in (("GET", ("upload", "quota-check")), ("PUT", ("commit", "block", "commit/HEAD")),
                           ("POST", ("check-fs", "recv-fs", "check-blocks"))):
        for route in routes:
            expected[method, route, 200] = upload
    if not owner:
        expected["GET", "upload", 403] = 1 if first else 2
    require(actual == expected and (not first or any(row[1:] == ["GET", "commit/HEAD", 200] for row in requests)),
            f"{actor} 克隆、增量上传下载或拒绝请求不符")


def settle(server, db, result):
    files = [probe.RIGHT, probe.A, probe.B, probe.LIVE]
    if result["phase"] == "handoff":
        files.append(probe.C)
    end = time.monotonic() + 30
    while True:
        rows = live.poll(server, db)
        require(dav.target(rows, "Branch", REPO)[2:] == ["master", result["after"]], "实际业务分支不符")
        if ([r[2:] for r in rows["RepoSize"] if r[1] == REPO] == [[sum(map(len, files)), result["after"]]]
                and [r[2] for r in rows["RepoFileCount"] if r[1] == REPO] == [len(files)]):
            return rows
        require(time.monotonic() < end, "库统计未收敛")
        time.sleep(.1)


def expected_trees(conflict):
    left, right = {"left.txt": probe.LEFT}, {"right.txt": probe.RIGHT}
    merged = left | right
    a, b = right | {"left.txt": probe.A}, right | {"left.txt": probe.B}
    both = a | {conflict: probe.B}
    live = both | {"live.txt": probe.LIVE}
    denied = live | {"denied.txt": probe.DENIED}
    return {
        "clone": ({}, {}), "offline": (left, right), "publish-left": (left, right), "merge": (merged, merged),
        "concurrent": (a, b), "update-left": (a, b), "conflict": (both, both), "reconnected": (both, both),
        "live": (live, live), "deny": (live, denied), "read-back": (live, denied),
        "continue": (live | {"after.txt": probe.C}, denied),
    }


def check_events(result, before, conflict, denied, *, pending=None):
    first = result["phase"] == "first"
    events = result["events"]
    require(len(events) == (10 if first else 2)
            and all(e.keys() == {"name", "head", "trees", "branches"} for e in events), "缺少桌面记录或字段错误")
    if first:
        conflict, = set(events[6]["trees"]["owner"]) - {"left.txt", "right.txt"}
        require(re.fullmatch(r"left \(SFConflict reader@example\.test \d{4}-\d\d-\d\d-\d\d-\d\d-\d\d\)\.txt", conflict),
                "同名冲突路径不符")
        denied = events[-1]["branches"]["reader"]["local"]
    expected = expected_trees(conflict)
    names = list(expected)[:-2] if first else list(expected)[-2:]
    require([e["name"] for e in events] == names and result["before"] == before, "桌面步骤或起始分支不符")
    cases = []
    seen = {before}
    local_committed = set()
    for event in events:
        name, head = event["name"], event["head"]
        require(re.fullmatch("[a-f0-9]{40}", head), "分支格式不符")
        published = name in ("publish-left", "merge", "update-left", "conflict", "live", "continue")
        require(head not in seen if published else head == before, name + " 核心分支变化不符")
        trees = {actor: probe.manifest(files) for actor, files in zip(probe.ACTORS, expected[name], strict=True)}
        require(event["trees"] == trees, name + " 目录树或文件内容错误")
        remote = before if name in ("publish-left", "update-left", "continue") else head
        local = denied if name in ("deny", "read-back", "continue") else remote
        expected_branches = {"owner": {"local": head, "master": head}, "reader": {"local": local, "master": remote}}
        # 工作区监视器即使断网也可先提交。只接受本轮随后被服务端合并的已核实父提交。
        for actor, oid in (pending or {}).get(name, {}).items():
            if event["branches"][actor]["local"] == oid:
                local_committed.add((actor, oid))
            if (actor, oid) in local_committed:
                expected_branches[actor]["local"] = oid
        require(event["branches"] == expected_branches, name + " 客户端分支不符")
        cases.append({"name": name, "phase": result["phase"], "publish": published, "trees": {
            actor: {("$conflict" if path == conflict else path): sha for path, sha in files.items()}
            for actor, files in trees.items()}})
        seen.add(head)
        before = head
    require(result["after"] == before and re.fullmatch("[0-9a-f]{40}", denied) and denied not in seen,
            "最后提交或被拒绝的本地分支不符")
    return cases, conflict, denied


def pending_commits(root, result):
    if result["phase"] != "first":
        return {}
    heads = {row["name"]: row["head"] for row in result["events"]}
    pending = {}
    for offline, published, merged in (("offline", "publish-left", "merge"),
                                       ("concurrent", "update-left", "conflict")):
        parents = json.loads(dav.objects.object_data(root, REPO, "commits", heads[merged]))
        reader = parents["second_parent_id"]
        require(re.fullmatch("[0-9a-f]{40}", reader) and reader not in heads.values(), "缺少独立的读者提交")
        pending[offline] = {"owner": heads[published], "reader": reader}
        pending[published] = {"reader": reader}
    return pending


def inspect_storage(root, history, other, result, conflict):
    """只取提交时间和目录项时间作为变量。逐字节重建桌面快进、分叉、双亲合并及 C 续写。"""
    v1 = dav.v1
    heads = {row["name"]: row["head"] for row in result["events"]}
    window = result["window"]
    commits = []
    by_id = {history.head: history.entries}

    def read(kind, oid):
        return json.loads(dav.objects.object_data(root, REPO, kind, oid))

    def check(oid, actor, parent, name, body, *, second=None, handoff=False):
        actual = read("commits", oid)
        stamp = sql.in_window(actual["ctime"], window)
        user = actor + "@example.test"
        entries = {e["name"]: e for e in by_id[parent]}
        if second:
            copied, = (e for e in by_id[second] if e["name"] == name)
            if name == "left.txt":
                stamp_text = time.strftime("%Y-%m-%d-%H-%M-%S", time.gmtime(copied["mtime"]))
                require(conflict == f"left (SFConflict {probe.READER} {stamp_text}).txt", "冲突名称时间不符")
                copied = dict(copied, name=conflict)
            entries[copied["name"]] = copied
        else:
            entry, = [e for e in read("fs", actual["root_id"])["dirents"] if e["name"] == name]
            mtime = sql.in_window(entry["mtime"], window)
            require(mtime <= stamp, "目录项晚于提交")
            history.store("blocks", body)
            file_id = history.store("fs", v1.fs_bytes(v1.file_object(body)))
            entries[name] = {"id": file_id, "name": name, "mode": 0o100644, "modifier": user,
                             "size": len(body), "mtime": mtime}
        history.entries = by_id[oid] = sorted(entries.values(), key=lambda entry: entry["name"], reverse=True)
        desc = f'Added or modified "{name}".\n'
        if second:
            desc = f'Added or modified "{conflict}".\n' if name == "left.txt" else "Auto merge by system"
        if handoff:
            desc = f'Added "{name}"'
        desktop = not (second or handoff)
        commit = {
            "commit_id": oid, "root_id": history.directory(history.entries), "repo_id": REPO,
            "creator_name": user, "creator": probe.device(actor) if desktop else v1.ZERO, "description": desc,
            "ctime": stamp, "parent_id": parent, "second_parent_id": second, "repo_name": "personal",
            "repo_desc": "Synthetic permission fixture", "repo_category": None,
            **({"device_name": actor, "client_version": "9.0.22"} if desktop else {}),
            "no_local_history": 1, "version": 1,
        }
        if second:
            if name == "left.txt":
                commit["conflict"] = 1
            commit["new_merge"] = 1
        require(actual == commit and history.store("commits", json.dumps(commit, ensure_ascii=False).encode()) == oid,
                "提交元数据、描述、父链或根目录与场景不符")
        history.commits.append(commit)
        commits.append({"commit": commit, "entries": history.entries, "size": history.size})

    if result["phase"] == "first":
        for base, left, merge, name, a, b in (
            ("clone", "publish-left", "merge", "right.txt", probe.LEFT, probe.RIGHT),
            ("merge", "update-left", "conflict", "left.txt", probe.A, probe.B),
        ):
            parent, first, merged = heads[base], heads[left], heads[merge]
            second = read("commits", merged)["second_parent_id"]
            check(first, "owner", parent, "left.txt", a)
            check(second, "reader", parent, name, b)
            check(merged, "reader", first, name, None, second=second)
        check(heads["live"], "owner", heads["conflict"], "live.txt", probe.LIVE)
    else:
        check(heads["continue"], "owner", heads["read-back"], "after.txt", probe.C, handoff=True)
    require(history.head == result["after"], "最后提交与实际 master 不一致")
    history.verify(root, other)
    return commits


def check_database(rows, counters, history, result, observed):
    first = result["phase"] == "first"
    if first:
        sql.remove(rows, "SharedRepo", {REPO})
        sql.insert(rows, counters, "RepoSize", REPO, history.size, history.head)
        sql.insert(rows, counters, "RepoFileCount", REPO, len(history.entries))
        if counters:
            # 每次桌面 PUT commit 在 MySQL 暂存一条记录，发布时删除。
            counters["LastGCID"] += 5
    for index, actor in enumerate(probe.ACTORS):
        if first:
            token = result["issued"][actor]
            sql.insert(rows, counters, "RepoUserToken", REPO, actor + "@example.test", token)
            sql.insert(rows, counters, "RepoTokenPeerInfo", token, probe.device(actor), "127.0.0.1", actor, 0, None)
        if first or actor == "owner":
            peer = observed["RepoTokenPeerInfo"][index]
            rows["RepoTokenPeerInfo"][index][5] = sql.in_window(peer[5], result["window"])
    rows = sql.first.published(rows, history)
    changed = [key for key in rows if rows[key] != observed[key]]
    require(observed == rows, f"核心业务表、设备、权限或同步授权不符 {changed}")
    return rows


def run_phase(api, backend, current, dest, rows, db, sql_dir, phase, factory, programs, consumers, devices):
    original = factory is None or phase == "handoff"
    instance = (api.CServer if original else factory)(current, db)
    instance.web_env.update(ENABLE_NOTIFICATION_SERVER="true", INNER_NOTIFICATION_SERVER_URL=live.probe.URL)
    with instance as server:
        process = web.identify(api, server, backend, db, original, programs, web.config(backend, "internal"))
        programs["config"] = server.evidence["config"]
        live.network(api, server.container_id, "none" if db is None else "container:" + db.container_id)
        cc.connect(api, server)
        scripts = [*live.SCRIPTS, "live_notifications_probe", "two_client_relay"]
        for script in [*(HERE / (n + ".py") for n in scripts), Path(api.__file__).with_name("c_identity.py")]:
            api.docker("cp", script, f"{server.container_id}:/tmp/{script.name}")
        require(live.poll(server, db) == rows, "启动前后核心业务行不一致")
        with live.notification_db(api, server, db, sql_dir) as mysql:
            dependency = live.start_service(api, server, mysql, db is None)
            payload = {"pid": process["pid"], "backend": backend, "phase": phase}
            if phase == "handoff":
                api.docker("cp", "-", f"{server.container_id}:/tmp", data=devices)
            result = server.run(PROBE, payload, timeout=260)
            verify(payload, result, consumers)
            process.update(binary=server.evidence["binary"], socket=server.evidence["socket"],
                           notification_db=dependency, phase=phase, core_port=8082, notification_port=8083,
                           **{key: result[key] for key in ("notification_pid", "notification_sha256",
                                                           "peer_pid", "desktops", "python")})
            observed = settle(server, db, result)
            server.stop_and_export(dest)
            if phase == "first":
                # 客户端私有配置仅经内存转交给接管容器，不导出到宿主机目录或报告。
                devices = subprocess.check_output(
                    ["docker", "cp", f"{server.container_id}:/tmp/two-clients", "-"], timeout=30)
        return result, process, observed, devices


def run_copy(api, backend, root, dump, source, sql_dir, factory, programs, consumers):
    with cc.sandbox(api, dump) as db, TemporaryDirectory(prefix="desktop-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        uuid = dav.base.restore(api, db, dump, source)
        require(db is None or uuid != source["mysql_uuid"], "复用了造数实例")
        rows, rest, counters = sql.stopped(api, current, db)
        storage = data.storage(api, current)
        require(storage == source["storage"] and not rows["RepoUserToken"], "未还原 v2 个人库")
        history, other = dav.seed_history(current, rows)
        report = {"input_sha256": api.digest([rows, rest, counters, storage]), "mysql_uuid": uuid,
                  "cases": [], "processes": [], "phases": {}}
        conflict = denied = devices = issued = None
        for phase in ("first", "handoff"):
            with dav.step(phase):
                dest = Path(tmp) / phase
                dest.mkdir()
                result, process, observed, devices = run_phase(
                    api, backend, current, dest, rows, db, sql_dir, phase, factory, programs, consumers, devices)
                cases, conflict, denied = check_events(result, history.head, conflict, denied,
                                                        pending=pending_commits(dest, result))
                commits = inspect_storage(dest, history, other, result, conflict)
                if phase == "first":
                    issued = result["issued"]
                require(issued == result["issued"], "接管后授权发生变化")
                rows = check_database(rows, counters, history, result, observed)
                stopped, other_rows, keys = sql.stopped(api, dest, db)
                require(live.probe.token_fingerprints(stopped) == rows and (other_rows, keys) == (rest, counters),
                        "停服后行、主键、模式或其他业务表发生非预期变化")
                report["processes"].append(process)
                report["cases"].extend(cases)
                report["phases"][phase] = {**{k: result[k] for k in ("before", "after", "window", "events")},
                                           "commits": commits, "storage": data.storage(api, dest),
                                           "database_sha256": api.digest([rows, rest, counters])}
                current = dest
        return report


def check_dependencies(backend, copies):
    instances, containers = set(), set()
    services = {proc["container"] for report in copies for proc in report["processes"]}
    for report in copies:
        for proc in report["processes"]:
            db = proc["notification_db"]
            require(db["dedicated"] is (backend == "sqlite") and db["connections"] == 1
                    and (backend == "sqlite" or db["uuid"] == report["mysql_uuid"]),
                    "通知服务未连接本次临时实例")
            instances.add(db["uuid"])
            containers.add(db["container"])
    count = len(copies) * (2 if backend == "sqlite" else 1)
    require(len(services) == 2 * len(copies) and len(instances) == len(containers) == count
            and services.isdisjoint(containers), "服务或伴随实例复用")


def run(api, backend, image, candidate=None, *, sql_dir=None):
    require(backend in ("sqlite", "mysql") and api.REVISION == build.hub.C == dav.share.REVISION
            and REPO == dav.REPO, "后端、服务或 v2 写入目标不符")
    programs, copies = {}, []
    consumers = {"desktop": build.CLIENT, "notification": api.REVISION, "go": build.GO, "go_inputs": build.INPUTS,
                 "websocket": True, **build.artifacts(image)}
    with TemporaryDirectory(prefix="desktop-v2-") as tmp:
        root = Path(tmp)
        dump, source = data.prepare(api, backend, root, "granted", sql_dir, record_uuid=True)
        source.update(snapshot="granted", v2_manifest=data.MANIFEST, storage=data.storage(api, root), repo=REPO)
        if backend == "mysql":
            sql.first.TABLES["LastGCID"] = "repo_id,SHA2(client_id,256),gc_id"
        else:
            sql.first.TABLES.pop("LastGCID", None)
        factories = [("C1", None), ("C2", None)]
        if candidate is not None:
            factories.append(("candidate", candidate))
        for name, factory in factories:
            with dav.step(f"{backend} {name}"):
                copies.append(run_copy(api, backend, root, dump, source, sql_dir, factory, programs, consumers))
                require(programs["image"] == image, "桌面镜像不符")
                if len(copies) >= 2:
                    digest = cc.compare(api, copies, {"backend": backend, "container": None})
                    check_dependencies(backend, copies)
    return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": api.REVISION,
            "client": dav.share.CLIENT, "client_sha256": web.CLIENT_SHA, "programs": programs, "source": source,
            "consumers": consumers, "calls": len(copies[0]["cases"]), "cases": copies[0]["cases"], "sha256": digest,
            "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}


def main(argv=None):
    hub.run_live_suite(argv, __doc__, "two-client", run, hub.baseline, image_provider=build.checked_image)


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError) as exc:
        sys.exit(f"双桌面实测失败，{exc}")
    except subprocess.SubprocessError:
        sys.exit("双桌面实测失败，隔离进程异常")
