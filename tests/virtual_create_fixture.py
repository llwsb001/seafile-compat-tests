"""v6 虚拟库和基准提交。以同端 C 造出的停服快照分别运行两份 C 和可选候选。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID

HERE = Path(__file__).resolve().parent
fx = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_fixture.py")))
sql, first, cc, share, v1 = fx.sql, fx.first, fx.cc, fx.share, fx.v1
require, target, step, PHASES = fx.require, fx.target, fx.step, fx.PHASES
REQUESTS = "537b0f6cad303216ad2c90ace1ccbc5bf829f0cf3751ef89afd65fdafb610696"
EXPECTED = "7f82bb2691d24b0d4424e450637c267c99c599c373b6c4342fc7b6efecc36416"
PROFILE = "directory-and-nested-virtual"
CREATE, BASE = "create_virtual_repo", "set_base_commit"
MISSING = "00000000-0000-4000-8000-000000000000"
REJECTED = "b" * 40
PATHS = {"virtual": "/team", "nested": "/team/nested", "archive": "/archive",
         "rejected": "/rejected", "item": "/archive/item"}


def failure(name, request, message, code=503):
    item = step(name, request, -1 if request[0] == BASE else None)
    item["raw"].update(err_code=code, err_msg=message)
    item["python"] = {"error": message}
    return item


def plan():
    profile = cc.frozen("v6/virtual.json", REQUESTS)["profiles"][PROFILE]
    answers = cc.frozen("v6/virtual.expected.json", EXPECTED)[PROFILE]
    require(profile["snapshot"] == "permissions" and profile["management"]
            and profile["symbols"]["owner"] == v1.OWNER, "虚拟库冻结输入不符")
    for phase, count in zip(("c_setup", *PHASES[:3]), (2, 7, 1, 1), strict=True):
        require(len(profile[phase]) == count, "缺少冻结步骤")
        for item, answer in zip(profile[phase], answers[phase], strict=True):
            require(item["name"] == answer["name"], "冻结请求或响应错位")
            item.update(frozen=True, raw=answer["raw"], python=answer["python"], rows=answer.get("sqlite", {}))
            for spec in item.get("inspect", {}).values():
                spec.setdefault("params", [])
    # 保留冻结的空 nested 和两次列表响应。在另一棵子树加入非空文件，验证实际存储归属。
    for key in ("raw", "python"):
        profile["after_restart"][0][key]["ret"][0]["mtime"] = "$nested_mtime"
    profile["c_setup"] += [
        step("C-makes-archive", ["seafile_mkdir_with_parents", "$origin", "/", "archive/item", "$owner"]),
        step("C-makes-rejection-target", ["seafile_post_dir", "$origin", "/", "rejected", "$owner"]),
        step("C-writes-payload", [first.POST, "$origin", v1.INPUT, "/archive/item", "payload.txt", "$owner"]),
    ]
    steps = profile["steps"]
    create = [CREATE, "$origin", "/archive", "v6 team", "archive desc", "$other_owner", None]
    steps += [
        step("read-only-origin", ["set_repo_status", "$origin", 1]),
        step("reuse-read-only", [CREATE, "$origin", "team", *create[3:]], "$virtual"),
        failure("read-only-new-path", create, "Unnormal repo status", 500),
        step("restore-origin", ["set_repo_status", "$origin", 0]),
        {**step("nonempty-same-name", create, "$archive"), "capture": "archive"},
    ]
    for index, field in enumerate(("origin", "path", "name", "desc", "owner"), 1):
        request = create.copy()
        request[index] = None
        steps.append(failure("null-" + field, request, "Argument should not be null"))
    steps += [
        failure("malformed-origin", [CREATE, "bad", *create[2:]], "Invalid repo id"),
        failure("absent-origin", [CREATE, MISSING, *create[2:]], "Origin library not exists", 500),
        failure("file-as-directory", [CREATE, "$archive", "item/payload.txt", *create[3:]], "Bad path"),
        failure("reject-summary", [CREATE, "$origin", "rejected", "reject", "reject desc", "$owner", ""],
                "Failed to add repo info", 500),
        step("reuse-partial", [CREATE, "$origin", "/rejected/", *create[3:]], "$rejected"),
    ]
    for name, repo, oid in (
        ("null-id", None, "$origin_head"), ("null-commit", "$virtual", None),
        ("invalid-id", "bad", "$origin_head"), ("short-commit", "$virtual", "abc"),
        ("upper-commit", "$virtual", "A" * 40), ("nonhex-commit", "$virtual", "g" * 40),
        ("ordinary", "$origin", "$origin_head"), ("absent", MISSING, "$origin_head"),
    ):
        message = "Virtual repo not found" if name in ("ordinary", "absent") else "Invalid arguments"
        steps.append(failure("base-" + name, [BASE, repo, oid], message))
    steps += [
        step("missing-object-accepted", [BASE, "$virtual", "a" * 40]),
        step("reject-base-update", [BASE, "$virtual", REJECTED]),
        step("move-base-to-parent", [BASE, "$virtual", "$parent"]),
        step("same-base", [BASE, "$virtual", "$parent"]),
        step("reuse-keeps-base", [CREATE, "$origin", "team", *create[3:]], "$virtual"),
    ]
    profile["after_restart"].append(step("restart-partial", [CREATE, "$origin", "rejected", *create[3:]], "$rejected"))
    profile["after_c_handoff"] += [
        step("C-restores-base", [BASE, "$virtual", "$origin_head"]),
        {**step("C-creates-nested", [CREATE, "$archive", "item", "item", "C child", "$owner", ""], "$item"),
         "capture": "item"},
    ]
    profile["verify"] = [step("reuse-C-child", [CREATE, "$origin", "/archive/item/", *create[3:]], "$item")]
    for phase in PHASES:
        if phase in PHASES[2:]:
            profile[phase].append(step(phase + "-child-file", [first.LOOKUP, "$item", "/payload.txt"], fx.FILE))
        profile[phase] += [
            step(phase + "-owner", ["seafile_get_repo_owner", "$virtual"], "$owner"),
            step(phase + "-owner-permission", ["check_permission", "$archive", "$owner"], "rw"),
            step(phase + "-caller-permission", ["check_permission", "$archive", "$other_owner"], None),
            step(phase + "-file", [first.LOOKUP, "$archive", "/item/payload.txt"], fx.FILE),
            step(phase + "-blocks", ["seafile_list_file_blocks", "$archive", fx.FILE, 0, -1], "$blocks"),
            step(phase + "-size", ["seafile_server_repo_size", "$archive"], 69),
            step(phase + "-no-event", ["pop_event", "seaf_server.event"], None),
        ]
    return profile


def faults(root, db, *, remove=False):
    statements = []
    for name, operation, condition in (
        ("reject_info", "INSERT ON RepoInfo", "NEW.name='reject'"),
        ("reject_base", "UPDATE ON VirtualRepo", f"NEW.base_commit='{REJECTED}'"),
    ):
        prefix = f"CREATE TRIGGER {name} BEFORE {operation}"
        if remove:
            statements.append("DROP TRIGGER " + name)
        elif db is None:
            statements.append(prefix + f" WHEN {condition} BEGIN SELECT RAISE(ABORT,'fixture'); END")
        else:
            statements.append(prefix + f" FOR EACH ROW BEGIN IF {condition} THEN "
                              "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='fixture'; END IF; END")
    if db is None:
        cc.seed_rows(root, db, {"seed": [{"sql": stmt, "params": []} for stmt in statements]})
    else:
        db._admin(("USE seafile_db;\nDELIMITER $$\n" + "$$\n".join(statements) + "$$\nDELIMITER ;\n").encode())


def files(api, root):
    storage = root / "seafile-data/storage"
    return {p.relative_to(storage).as_posix(): api.file_sha256(p) for p in storage.rglob("*") if p.is_file()}


def record(api, phase, item, symbols, call):
    case = fx.response(api, phase, item, symbols, call)
    # fx.probe 已核实客户端实际发送的请求。跨副本只比较相应的符号请求。
    case["request"] = api.digest(item["request"])
    return case


def source_tree(root, symbols, rows, history):
    """从来源 master 逐层读取并复算实际 FS、文件和块。未参与复算的旧对象一律保留摘要。"""
    origin = symbols["origin"]
    head = target(rows, "Branch", origin)[3]
    require(history[-1][0] == head and target(rows, "RepoOwner", origin)[2] == v1.OWNER
            and target(rows, "RepoSize", origin)[2:] == [69, head]
            and target(rows, "RepoFileCount", origin)[2] == 1, "来源库统计、所有者或 master 不符")
    parent = None
    for oid, window in history:
        commit = fx.commit(root, origin, oid)
        sql.in_window(commit["ctime"], window)
        require(commit["parent_id"] == parent and commit["creator_name"] == v1.OWNER
                and commit["repo_name"] == "v6 virtual source" and commit["version"] == 1, "来源提交或父链不符")
        parent = oid
    symbols.update(origin_head=head, parent=commit["parent_id"])

    def directory(oid, names):
        obj = json.loads(fx.object_data(root, origin, "fs", oid))
        require(obj["type"] == 3 and obj["version"] == 1
                and [entry["name"] for entry in obj["dirents"]] == names, "来源目录不符")
        return obj["dirents"]

    team, rejected, archive = directory(commit["root_id"], ["team", "rejected", "archive"])
    nested, = directory(team["id"], ["nested"])
    child, = directory(archive["id"], ["item"])
    payload, = directory(child["id"], ["payload.txt"])
    require(nested["id"] == rejected["id"] == v1.ZERO
            and all(e["mode"] == 0o40000 for e in (team, nested, archive, child, rejected)), "来源目录类型不符")
    symbols["nested_mtime"] = sql.in_window(nested["mtime"], history[1][1])
    content = fx.SAMPLE.read_bytes()
    block = v1.sha1(content)
    require(payload["mode"] == 0o100644 and payload["id"] == fx.FILE and payload["size"] == len(content) == 69
            and fx.object_data(root, origin, "fs", fx.FILE) == v1.fs_bytes(v1.file_object(content))
            and fx.object_data(root, origin, "blocks", block) == content, "来源文件对象或块不符")
    symbols["blocks"] = block + "\n"
    return {"virtual": team["id"], "nested": nested["id"], "archive": archive["id"],
            "item": child["id"], "rejected": rejected["id"]}


def prepare(api, backend, tmp, programs, profile, sql_dir):
    base, root = tmp / "v2", tmp / "source"
    base.mkdir()
    root.mkdir()
    if backend == "mysql" and sql_dir is None:
        sql_dir = fx.mysql_scripts(api, tmp)
    snapshot, info = share.data.prepare(api, backend, base, "granted", sql_dir)
    symbols, history = profile["symbols"].copy(), []
    info.update(cases=[], v2_manifest=share.data.MANIFEST, v6=[REQUESTS, EXPECTED], payload_sha256=fx.PAYLOAD)
    with cc.sandbox(api, snapshot) as db:
        if db is not None:
            db.restore(snapshot)
            info["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == info["mysql_image"],
                    "造数 MySQL 镜像不符")
        rows, _, keys = sql.stopped(api, base, db)
        with api.CServer(base, db) as server:
            info["process"] = fx.identify(api, server, db, programs, True)
            for item in profile["c_setup"]:
                previous = rows
                request, call = fx.probe(api, server, db, item, symbols)
                info["cases"].append(record(api, "c_setup", item, symbols, call))
                rows, origin = call["rows"], symbols["origin"]
                history.append((target(rows, "Branch", origin)[3], call["window"]))
                if request[0] == first.POST:
                    before = {**rows, "RepoSize": previous["RepoSize"], "RepoFileCount": previous["RepoFileCount"]}
                    expected = deepcopy(before)
                    sql.insert(expected, keys, "RepoSize", origin, 69, history[-1][0])
                    sql.insert(expected, keys, "RepoFileCount", origin, 1)
                    fx.settled(server, db, before, expected, rows, item["name"])
            server.stop_and_export(root)
        rows, other, counters = sql.stopped(api, root, db)
        require(rows == expected, "造数停服后行不符")
        snapshot = db.snapshot() if db else None
        roots = source_tree(root, symbols, rows, history)
        info.update(origin=origin, head=symbols["origin_head"], parent=symbols["parent"], roots=roots,
                    storage=share.data.storage(api, root), rows_sha256=api.digest(rows), other_sha256=other,
                    counters_sha256=api.digest(counters),
                    database_sha256=hashlib.sha256(snapshot).hexdigest() if db else share.database(api, root, db))
        return SimpleNamespace(root=root, snapshot=snapshot, info=info, symbols=symbols, rows=rows,
                               other=other, counters=counters, files=files(api, root))

def check_id(rid):
    require(isinstance(rid, str) and str(UUID(rid)) == rid and UUID(rid).version == 4, "生成的库 ID 不是 UUID v4")


def probe(api, server, db, item, symbols):
    if db is not None or not item.get("capture"):
        return fx.probe(api, server, db, item, symbols)
    # 与 C 造数的文件写入一样，先结束客户端进程，再在下一次 RPC 前取 SQLite 一致快照。
    # 同一探针立即开读事务会与后台统计的 COMMIT 争锁。只发一次请求，不重试写入。
    request = cc.substitute(item["request"], symbols)
    require(request[0] == CREATE and not item.get("inspect"), "未识别的异步写入")
    payload = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
    payload.update(client_sha256=fx.CLIENT_SHA256, queries={}, batch=[{"request": request}])
    call, = server.run(HERE / "repo_trash_probe.py", payload)
    require(call["request"] == api.digest(request), "创建虚拟库的实际请求不符")
    rid = json.loads(call["text"])["ret"]
    check_id(rid)
    require(rid not in symbols.values(), "虚拟库 ID 重复")
    symbols[item["capture"]] = rid
    call["rows"] = fx.poll(server, db)
    return request, call


def initial_commit(repo, root, name, desc, stamp):
    obj = {
        "commit_id": "", "root_id": root, "repo_id": repo,
        "creator_name": v1.OWNER, "creator": v1.ZERO, "description": desc,
        "ctime": stamp, "parent_id": None, "second_parent_id": None,
        "repo_name": name, "repo_desc": desc, "repo_category": None,
        "no_local_history": 1, "version": 1,
    }
    obj["commit_id"] = v1.commit_id(json.dumps(obj).encode())
    return obj


class State:
    def __init__(self, seed):
        self.symbols, self.roots = seed.symbols.copy(), seed.info["roots"]
        self.rows, self.counters = deepcopy(seed.rows), seed.counters.copy()
        self.files, self.views = seed.files.copy(), {}

    def publish(self, alias, request, call):
        """基准指向来源 master，根来自来源子树。即使 RepoInfo 拒写也已生成前四行和提交。"""
        rows, window = call["rows"], call["window"]
        partial = alias == "rejected"
        if partial:
            rid, = [r[1] for r in rows["VirtualRepo"] if r[2:4] == [self.symbols["origin"], PATHS[alias]]]
            check_id(rid)
            self.symbols[alias] = rid
        rid, root = self.symbols[alias], self.roots[alias]
        require(all(r[1] != rid for r in self.rows["Repo"]), "重用已有库 ID")
        head = target(rows, "Branch", rid)[3]
        name, desc = request[3:5]
        if partial:
            # 拒写时没有摘要时间。从本次调用窗口逐秒复算，要求唯一匹配。
            stamp, = [t for t in range(window[0], window[1] + 1)
                      if initial_commit(rid, root, name, desc, t)["commit_id"] == head]
        else:
            stamp = target(rows, "RepoInfo", rid)[3]
        obj = initial_commit(rid, root, name, desc, sql.in_window(stamp, window))
        require(head == obj["commit_id"], "虚拟库提交与来源子树、说明或所有者不符")
        self.files[f"commits/{rid}/{head[:2]}/{head[2:]}"] = hashlib.sha256(json.dumps(obj).encode()).hexdigest()
        base = self.symbols["origin_head"]
        fields = {"VirtualRepo": [self.symbols["origin"], PATHS[alias], base],
                  "Branch": ["master", head], "RepoHead": ["master"], "Repo": []}
        size = count = None
        if not partial:
            size, count = (69, 1) if alias in ("archive", "item") else (0, 0)
            fields.update(RepoInfo=[name, stamp, 1, 0, v1.OWNER, 0, None], RepoOwner=[v1.OWNER],
                          RepoSize=[size, head], RepoFileCount=[count])
        for table, values in fields.items():
            sql.insert(self.rows, self.counters, table, rid, *values)
        self.views[alias] = {"repo": rid, "path": PATHS[alias], "root": root, "head": head, "base": base,
                             "window": window, "ctime": stamp, "size": size, "file_count": count,
                             "owner": None if partial else v1.OWNER}

    def apply(self, item, request, call):
        if request[0] == CREATE:
            if alias := item.get("capture"):
                self.publish(alias, request, call)
            elif item["name"] == "reject-summary":
                self.publish("rejected", request, call)
        elif request[0] == "set_repo_status":
            for rid in [request[1], *(view["repo"] for view in self.views.values())]:
                target(self.rows, "RepoInfo", rid)[7] = request[2]
        elif request[0] == BASE and item["raw"] == {"ret": 0} and request[2] != REJECTED:
            rid, base = request[1:]
            target(self.rows, "VirtualRepo", rid)[4] = base
            self.views[item["request"][1][1:]]["base"] = base

    def export(self, api, root, db, other, frames):
        require(sql.stopped(api, root, db) == (self.rows, other, self.counters), "停服后业务行、模式或主键不符")
        require(files(api, root) == self.files, "提交原文、来源对象或虚拟库存储归属不符")
        return {"storage": share.data.storage(api, root), "views": deepcopy(self.views),
                "frames_sha256": api.digest(frames), "rows_sha256": api.digest(self.rows),
                "other_sha256": other, "counters_sha256": api.digest(self.counters)}


def run_copy(api, seed, profile, programs, factory):
    with TemporaryDirectory(prefix="virtual-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            db.restore(seed.snapshot)
            report["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(report["mysql_uuid"] != seed.info["mysql_uuid"]
                    and api.docker("inspect", "--format", "{{.Image}}", db.container_id) == seed.info["mysql_image"],
                    "MySQL 与造数实例重复或镜像不符")
        state = State(seed)
        require(sql.stopped(api, current, db) == (seed.rows, seed.other, seed.counters)
                and files(api, current) == seed.files, "未还原同端完整停服快照")
        report["input_sha256"] = api.digest([share.database(api, current, db), seed.info["storage"]])
        faults(current, db)
        before, schema, keys = sql.stopped(api, current, db)
        require(before == seed.rows and keys == seed.counters and schema != seed.other, "拒写触发器未生效或改变数据")
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            frames, immediate = [], {}
            with make(current, db) as server:
                report["processes"].append(fx.identify(api, server, db, programs, original))
                require(fx.poll(server, db) == state.rows, f"{phase} 启动后业务行不符")
                for item in profile[phase]:
                    request, call = probe(api, server, db, item, state.symbols)
                    case = record(api, phase, item, state.symbols, call)
                    frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                                   api.digest(call["typed"])])
                    before = deepcopy(state.rows)
                    state.apply(item, request, call)
                    if alias := item.get("capture"):
                        immediate[alias] = call["rows"] == state.rows
                        fx.settled(server, db, before, state.rows, call["rows"], item["name"])
                    else:
                        require(call["rows"] == state.rows, f"{item['name']} 业务行或主键不符")
                    report["cases"].append(case)
                server.stop_and_export(after)
            report["phases"][phase] = state.export(api, after, db, schema, frames)
            report["phases"][phase]["stats_immediate"] = immediate
            if phase == "steps":
                faults(after, db, remove=True)
                schema = seed.other
                require(sql.stopped(api, after, db) == (state.rows, schema, state.counters), "卸载拒写条件后数据不符")
            current = after
        return report


def compare(api, backend, seed, profile, copies):
    order = [(phase, item["name"], item["request"][0]) for phase in PHASES for item in profile[phase]]
    ids = set()
    for copy in copies:
        phases = copy["phases"]
        require(tuple(phases) == PHASES and len(copy["processes"]) == len(PHASES)
                and [(c["phase"], c["name"], c["method"]) for c in copy["cases"]] == order,
                "虚拟库调用、阶段或进程不完整")
        for a, b in (PHASES[:2], PHASES[2:]):
            fields = ("views", "rows_sha256", "counters_sha256", "storage")
            require(all(phases[a][key] == phases[b][key] for key in fields),
                    "重启后映射、统计、对象或主键发生变化")
        views = phases["verify"]["views"]
        require(views.keys() == PATHS.keys() and phases["steps"]["views"]["virtual"]["base"] == seed.info["parent"]
                and views["virtual"]["base"] == seed.info["head"], "接管前后基准提交或虚拟库不符")
        ids.update(view["repo"] for view in views.values())
    require(len(ids) == len(copies) * len(PATHS), "不同副本复用新建库 ID")
    return cc.compare(api, copies, {"backend": backend, "container": seed.info["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    require(replay.file_sha256(fx.SAMPLE) == fx.PAYLOAD, "v6 文件摘要不符")
    profile, programs = plan(), {}
    with TemporaryDirectory(prefix="virtual-source-") as tmp:
        seed = prepare(replay, backend, Path(tmp), programs, profile, sql_dir)
        copies = [run_copy(replay, seed, profile, programs, None) for _ in range(2)]
        digest = compare(replay, backend, seed, profile, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, profile, programs, candidate))
            compare(replay, backend, seed, profile, copies)
        cases = copies[0]["cases"]
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": seed.info, "calls": len(cases), "cases": cases, "sha256": digest,
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
