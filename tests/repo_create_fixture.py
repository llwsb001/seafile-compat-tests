"""在同一份 v2 停写快照上核对 v6 普通建库、重启、原版接管和续写。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import re
import runpy
import shutil
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
first = SimpleNamespace(**runpy.run_path(str(HERE / "first_file_fixture.py")))
share, v1, require = first.share, first.v1, first.require
cc = share.cc
CLIENT_SHA256 = "a10954c6d83bd21007d35c067544d37f5243dc5a9bc6cef17efc86a1353c1a52"
REQUESTS = "5e79da4b11bad821d38e66683b0a48e04e1918e6f44e53843a5f70124f945f6f"
EXPECTED = "a2823ab5b0ac0a856efa63f3679cf840fb90020ee12c18c5aa6e9024865b98aa"
PHASES = share.PHASES
NAME = "v6 ordinary"
DESCRIPTION = "compatibility fixture"
FILE = "handoff.txt"
TEMPLATE = "e07c30b2-3223-4267-b39c-bdf69e2affe3"


def plan():
    profile = cc.frozen("v6/ordinary.json", REQUESTS)["profiles"]["empty-library"]
    answers = cc.frozen("v6/ordinary.expected.json", EXPECTED)["empty-library"]
    require(profile["snapshot"] == "permissions" and profile["management"]
            and profile["symbols"] == {"owner": v1.OWNER}, "普通建库快照不符")
    result = {}
    for phase, count in zip(PHASES[:3], (3, 1, 3), strict=True):
        steps = profile[phase]
        require(len(steps) == len(answers[phase]) == count, "冻结步骤缺失")
        result[phase] = []
        for step, expected in zip(steps, answers[phase]):
            require(step["name"] == expected["name"], "冻结步骤次序不符")
            request = [v1.OWNER if arg == "$owner" else arg for arg in step["request"]]
            result[phase].append((step["name"], request, expected["raw"], expected["python"]))
    result["after_c_handoff"].append(current_root("C-reads-new-root"))
    result["verify"] = [
        read("verified-owner", ["seafile_get_repo_owner", "$repo"], v1.OWNER),
        ("verified-initial-root", [first.LIST, "$repo", "$head", "/"], {"ret": None}, {"ret": []}),
        current_root("verified-new-root"),
        read("verified-empty-file", [first.LOOKUP, "$repo", "/" + FILE], v1.ZERO),
        read("verified-size", ["seafile_server_repo_size", "$repo"], 0),
    ]
    for phase in PHASES:
        result[phase].append(read(phase + "-template", ["get_system_default_repo_id"], TEMPLATE))
    return result


class History(v1.History):
    """唯一借用的动态输入是通过格式和时间窗检查的库 ID、提交秒数和文件秒数。"""

    def append(self, window, ctime, mtime=None):
        initial = not self.commits
        require(len(self.commits) < 2 and len(window) == 2 and all(type(t) is int for t in window)
                and type(ctime) is int and 0 < window[0] <= ctime <= window[1],
                "提交时间不在写入窗口内")
        if initial:
            root, description = v1.ZERO, "Created library"
        else:
            require(type(mtime) is int and self.commits[0]["ctime"] <= mtime
                    and window[0] <= mtime <= ctime, "目录项时间不在写入窗口内")
            self.entries.append({"id": v1.ZERO, "mode": 0o100644, "modifier": v1.OWNER,
                                 "mtime": mtime, "name": FILE, "size": 0})
            root, description = self.directory(self.entries), f'Added "{FILE}"'
        commit = {
            "commit_id": "", "root_id": root, "repo_id": self.repo,
            "creator_name": v1.OWNER, "creator": v1.ZERO, "description": description,
            "ctime": ctime, "parent_id": None if initial else self.head, "second_parent_id": None,
            "repo_name": NAME, "repo_desc": DESCRIPTION, "repo_category": None,
            "no_local_history": 1, "version": 1,
        }
        commit["commit_id"] = v1.commit_id(json.dumps(commit).encode())
        self.store("commits", json.dumps(commit).encode())
        self.commits.append(commit)


def published(seed, history, *, pending=False):
    """由种子和预期提交生成整张表。空库没有统计行，首次写文件后两张统计表一起发布。"""
    rows = deepcopy(seed)
    rid, head = history.repo, history.head
    require(all(r[1] != rid for r in rows["Repo"]), "复用了已有库 ID")
    additions = {
        "Repo": [], "RepoOwner": [v1.OWNER], "RepoHead": ["master"], "Branch": ["master", head],
        "RepoInfo": [NAME, history.commits[-1]["ctime"], 1, 0, v1.OWNER, 0, None],
    }
    if history.entries and not pending:
        additions.update(RepoSize=[0, head], RepoFileCount=[1])
    for table, extra in additions.items():
        rows[table].append([rows[table][-1][0] + 1, rid, *extra])
    return rows


def stopped(api, root, db):
    if db is None:
        return first.stopped(api, root, db)
    rows = first.mysql_rows(db)
    # 新行推进相应表的自增值。先按每张表的实际主键校验，再比较其余 DDL 和业务数据。
    other, table = [], None
    for line in db.snapshot().splitlines():
        if line.startswith(b"CREATE TABLE `"):
            table = line.split(b"`")[1].decode()
        if table in rows:
            if line.startswith(f"INSERT INTO `{table}` ".encode()):
                continue
            if line.startswith(b") ENGINE="):
                counter = re.search(rb" AUTO_INCREMENT=(\d+)", line)
                require(counter and int(counter[1]) == rows[table][-1][0] + 1,
                        f"{table} 自增计数不符")
                line = line.replace(counter[0], b"")
        other.append(line)
    return rows, hashlib.sha256(b"\n".join(other)).hexdigest()


def record(api, phase, cases, step, call, symbols):
    name, request, raw, decoded = step
    require(call["request"] == api.digest(cc.substitute(request, symbols)), f"{name} 实际请求不符")
    require(call["text"] == first.compact(cc.substitute(raw, symbols)), f"{name} 原始响应不符")
    require(api.canonical(call["typed"]) == api.canonical(cc.substitute(decoded, symbols)),
            f"{name} 原版解码不符")
    # 至此动态值已经过逐字核实，才用对应符号比较不同副本。
    cases.append({"phase": phase, "name": name, "method": request[0], "request": api.digest(request),
                  "raw": hashlib.sha256(first.compact(raw).encode()).hexdigest(), "decoded": api.digest(decoded)})


def read(name, request, value):
    return name, request, {"ret": value}, {"ret": value}


def current_root(name):
    entry = {"obj-id": v1.ZERO, "obj-name": FILE, "mode": 0o100644, "version": 1, "mtime": "$mtime",
             "size": 0, "modifier": None, "permission": None, "is-locked": False,
             "lock-owner": None, "lock-time": 0, "is-shared": False}
    return (name, [first.LIST, "$repo", "$new_head", "/"], {"ret": [entry]},
            {"ret": [{key.replace("-", "_"): val for key, val in entry.items()}]})


class Session:
    def __init__(self, api, server, db, phase, cases, symbols):
        self.api, self.server, self.db = api, server, db
        self.phase, self.cases, self.symbols = phase, cases, symbols
        self.frames = []
        cc.connect(api, server)
        for name in ("ccnet_probe.py", "first_file_probe.py"):
            api.docker("cp", HERE / name, f"{server.container_id}:/tmp/{name}")

    def probe(self, step=None):
        ev = self.server.evidence
        requests = [cc.substitute(step[1], self.symbols)] if step else []
        payload = {key: ev[key] for key in ("pid", "binary", "sha256", "config")}
        payload.update(requests=requests, client_sha256=CLIENT_SHA256,
                       queries=first.sqlite_queries() if self.db is None else {})
        result = self.server.run(HERE / "repo_create_probe.py", payload) if requests or payload["queries"] else {}
        rows = first.mysql_rows(self.db) if self.db is not None else result["rows"]
        if not step:
            return None, rows
        call, = result["calls"]
        if requests[0][0] == "seafile_create_repo":
            rid = json.loads(call["text"])["ret"]
            require(isinstance(rid, str), "建库未返回库 ID")
            self.symbols["repo"] = rid
        if step[0] == "C-reads-new-root":
            entry, = json.loads(call["text"])["ret"]
            self.symbols["mtime"] = entry["mtime"]
        record(self.api, self.phase, self.cases, step, call, self.symbols)
        self.frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                            self.api.digest(call["typed"])])
        return call["window"], rows

    def check(self, step, expected):
        _, rows = self.probe(step)
        require(rows == expected, f"{step[0]} 数据库状态不符")

    def create(self, seed, steps):
        create, owner, event = steps
        window, rows = self.probe(create)
        history = History(self.symbols["repo"])
        history.append(window, first.target(rows, "RepoInfo", history.repo)[3])
        self.symbols["head"] = history.head
        expected = published(seed, history)
        require(rows == expected, "普通库、所有者、分支或摘要未即时发布")
        self.check(owner, expected)
        self.check(event, expected)
        return history

    def continue_write(self, seed, history, steps):
        empty, post, owner, current = steps
        self.check(empty, published(seed, history))
        window, immediate = self.probe(post)
        self.symbols["new_head"] = first.target(immediate, "Branch", history.repo)[3]
        _, owner_rows = self.probe(owner)
        _, listed = self.probe(current)
        history.append(window, first.target(immediate, "RepoInfo", history.repo)[3], self.symbols["mtime"])
        require(self.symbols["new_head"] == history.head, "续写提交 ID 复算不符")
        expected, pending = published(seed, history), published(seed, history, pending=True)
        settled = False
        for rows in (immediate, owner_rows, listed):
            require(rows == expected or (not settled and rows == pending), "续写发布、摘要或统计不符")
            settled = rows == expected
        deadline = time.monotonic() + 30
        while not settled:
            if time.monotonic() >= deadline:
                raise TimeoutError("续写统计未追上 master")
            time.sleep(0.1)
            _, rows = self.probe()
            require(rows in (pending, expected), "续写统计出现部分更新")
            settled = rows == expected
        return {"immediate": immediate == expected, "converged": True, "size": 0, "file_count": 1}


def run_copy(api, backend, seed, factory, programs):
    with TemporaryDirectory(prefix="create-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        result = {"processes": [], "cases": [], "phases": {}}
        if db is not None:
            db.restore(seed.snapshot)
            require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == seed.info["mysql_image"],
                    "MySQL 镜像与造数实例不同")
            result["mysql_uuid"] = db.query("SELECT @@server_uuid")
        baseline, other = stopped(api, current, db)
        require(baseline["SystemInfo"] == [[1, "default_repo_id", TEMPLATE]]
                and first.target(baseline, "RepoOwner", TEMPLATE)[2] == "System", "v2 默认模板不符")
        result["input_sha256"] = api.digest([share.database(api, current, db), share.data.storage(api, current)])
        symbols = {}
        for phase in PHASES:
            original = factory is None or phase in ("after_c_handoff", "verify")
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db) as server:
                process = share.identify(api, server, backend, db, original, programs)
                require(api.docker("inspect", "--format", "{{.Image}}", server.container_id) == programs["image"],
                        "实际服务镜像不符")
                result["processes"].append(process)
                session = Session(api, server, db, phase, result["cases"], symbols)
                *steps, template = seed.plan[phase]
                if phase == "steps":
                    history = session.create(baseline, steps)
                elif phase == "after_c_handoff":
                    result["stats"] = session.continue_write(baseline, history, steps)
                else:
                    unchanged = published(baseline, history)
                    for step in steps:
                        session.check(step, unchanged)
                expected = published(baseline, history)
                session.check(template, expected)
                server.stop_and_export(after)
            # 停服后逐字核对全部历史和 v2 旧对象，再把刚导出的副本交给下一个进程。
            history.verify(after, seed.objects)
            require(stopped(api, after, db) == (expected, other), f"{phase} 停服后的数据库不符")
            result["phases"][phase] = {
                "frames_sha256": api.digest(session.frames), "rows_sha256": api.digest(expected),
                "storage": share.data.storage(api, after), "head": history.head,
                "parent": history.commits[-1]["parent_id"], "root": history.commits[-1]["root_id"],
                "ctime": history.commits[-1]["ctime"],
            }
            current = after
        result["repo"] = history.repo
        return result


def compare(api, backend, copies):
    order = [(phase, step[0], step[1][0]) for phase, steps in plan().items() for step in steps]
    for copy in copies:
        require(len(copy["processes"]) == len(PHASES) and tuple(copy["phases"]) == PHASES,
                "进程或阶段缺失")
        require([(row["phase"], row["name"], row["method"]) for row in copy["cases"]] == order,
                "普通建库回放步骤缺失或次序不符")
    require(len({copy["repo"] for copy in copies}) == len(copies), "不同副本复用了生成的库 ID")
    return cc.compare(api, copies, {"backend": backend, "container": None})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "原版或数据库后端不符")
    programs = {}
    with TemporaryDirectory(prefix="create-v2-") as tmp:
        root = Path(tmp)
        steps = plan()
        snapshot, info = share.data.prepare(replay, backend, root, "granted", sql_dir)
        storage = root / "seafile-data/storage"
        objects = {p.relative_to(storage).as_posix(): replay.file_sha256(p) for p in storage.rglob("*") if p.is_file()}
        database = hashlib.sha256(snapshot).hexdigest() if snapshot else share.database(replay, root, None)
        info.update(storage=share.data.storage(replay, root), v2_manifest=share.data.MANIFEST,
                    database_sha256=database)
        seed = SimpleNamespace(plan=steps, root=root, snapshot=snapshot, objects=objects, info=info)
        copies = [run_copy(replay, backend, seed, None, programs) for _ in range(2)]
        digest = compare(replay, backend, copies)
        if candidate is not None:
            copies.append(run_copy(replay, backend, seed, candidate, programs))
            compare(replay, backend, copies)
        return {"backend": backend, "candidate_checked": candidate is not None,
                "c_revision": replay.REVISION, "client": share.CLIENT, "client_sha256": CLIENT_SHA256,
                "source": info, "programs": programs, "sha256": digest,
                "calls": len(copies[0]["cases"]), "cases": copies[0]["cases"],
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
