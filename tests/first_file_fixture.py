"""隔离普通 v1 库的首次文件写入。两份同端 C 自比通过后才运行可选候选。"""

from contextlib import closing, nullcontext
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
share = SimpleNamespace(**runpy.run_path(str(HERE / "share_read_fixture.py")))
v1 = SimpleNamespace(**runpy.run_path(str(HERE / "first_file_objects.py")))
require = share.require
POST = "seafile_post_file"
LIST = "seafile_list_dir_by_path"
COMMIT = "seafile_get_commit"
LOOKUP = "seafile_get_file_id_by_path"
SQLITE = {
    "config": ("config.db", "3eacab8f251167a3169539d7937673e9d9641f722783f1a0cfd6642d6d434327"),
    "groupmgr": ("groupmgr.db", "882ccb9544a78b7acd86e5245aab0e9bc81a49055ebccfe5e1351b5efb45c45d"),
    "org": ("orgmgr.db", "26ca67fc29c7bbfe6526c1a28765783a004931dd8185390921048aafb429c9d8"),
    "user": ("usermgr.db", "567c1314e4024b337484c807e391ad652f6129256223f6c11b3b2a6137fd93b4"),
    "seafile": ("seafile.db", "d2c5960510b92a67a9e33f93efe0ec875fcc82228f446ef477242f5e7b5f6b91"),
}
TABLES = {
    "Branch": "repo_id,name,commit_id",
    "RepoInfo": "repo_id,name,update_time,version,is_encrypted,last_modifier,status,type",
    "RepoSize": "repo_id,size,head_id",
    "RepoFileCount": "repo_id,file_count",
    "Repo": "repo_id",
    "RepoHead": "repo_id,branch_name",
    "RepoOwner": "repo_id,owner_id",
    "SystemInfo": "info_key,info_value",
    "VirtualRepo": "repo_id,origin_repo,path,base_commit",
}


def install(api, root, db, sql_dir):
    backend = "mysql" if db is not None else "sqlite"
    if sql_dir is None:
        # 定位 Rust 主工作树中的只读 C 检出。只读指定提交的安装脚本。
        listing = subprocess.check_output(["git", "worktree", "list", "--porcelain", "-z"],
                                          cwd=Path(api.__file__).parent)
        main = Path(listing.split(b"\0", 1)[0].removeprefix(b"worktree ").decode())
        sql_dir = root / "sql"
        sql_dir.mkdir()
        for name in ("ccnet", "seafile") if db is not None else SQLITE:
            script = subprocess.check_output([
                "git", "-C", main / "repos/seafile-server", "--no-replace-objects", "show",
                f"{share.REVISION}:scripts/sql/{backend}/{name}.sql",
            ])
            (sql_dir / f"{name}.sql").write_bytes(script)
    if db is not None:
        info = db.initialize(sql_dir)
        return {"sql_sha256": info["sql_sha256"], "mysql_image": info["image_id"],
                "mysql_version": info["version"], "mysql_uuid": db.query("SELECT @@server_uuid")}
    hashes = {}
    for name, (filename, expected) in SQLITE.items():
        script = (sql_dir / f"{name}.sql").read_bytes()
        hashes[name] = hashlib.sha256(script).hexdigest()
        require(hashes[name] == expected, "SQLite 安装 SQL 与锁定 C 版本不符")
        path = root / share.data.PATHS[filename]
        path.parent.mkdir(exist_ok=True, parents=True)
        with closing(sqlite3.connect(path)) as conn:
            conn.executescript(script.decode())
    return {"sql_sha256": hashes}


def sqlite_queries():
    return {table: f"SELECT rowid,{cols} FROM {table} ORDER BY rowid" for table, cols in TABLES.items()}


def mysql_rows(db):
    # 同一只读快照，避免把统计事务提交前后的 RepoSize 和 RepoFileCount 拼到一起。
    selects = [f"SELECT '{table}',HEX(JSON_ARRAY(id,{cols})) FROM {table} ORDER BY id" for table, cols in TABLES.items()]
    sql = "START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY;" + ";".join(selects) + ";COMMIT"
    rows = {table: [] for table in TABLES}
    for line in db.query(sql).splitlines():
        name, encoded = line.split("\t")
        rows[name].append(json.loads(bytes.fromhex(encoded)))
    return rows


def stopped(api, root, db):
    """停服后核对分支、统计和关联表的所有行和主键，另保存其它表与模式的摘要。"""
    if db is not None:
        rows = mysql_rows(db)
        exclude = tuple(f"INSERT INTO `{name}` ".encode() for name in TABLES)
        # 第一次还原后 mysqldump 会把已有列的 utf8mb4 字符集显式写出。
        # 只统一列声明，保留排序规则、索引、其它模式语句和业务数据。
        lines = []
        for line in db.snapshot().splitlines():
            if line.startswith(b"  `"):
                line = line.replace(b" CHARACTER SET utf8mb4 COLLATE utf8mb4_general_ci",
                                    b" COLLATE utf8mb4_general_ci")
            if not line.startswith(exclude):
                lines.append(line)
        return rows, hashlib.sha256(b"\n".join(lines)).hexdigest()
    rest = {}
    for name, relative in share.data.PATHS.items():
        with closing(sqlite3.connect((root / relative).as_uri() + "?mode=ro", uri=True)) as conn:
            exclude = ()
            if name == "seafile.db":
                rows = {table: [list(row) for row in conn.execute(sql)] for table, sql in sqlite_queries().items()}
                exclude = tuple(f'INSERT INTO "{table}" ' for table in TABLES)
            rest[name] = api.digest([line for line in conn.iterdump() if not line.startswith(exclude)])
    return rows, api.digest(rest)


def target(rows, table, repo):
    matches = [row for row in rows[table] if row[1] == repo]
    require(len(matches) == 1, f"目标库 {table} 缺行或重复")
    return matches[0]


def published(previous, history):
    """只有目标分支、摘要的更新时间和该库统计会变，主键也必须保留。"""
    rows = deepcopy(previous)
    rid = history.repo
    target(rows, "Branch", rid)[3] = history.head
    target(rows, "RepoInfo", rid)[3] = history.commits[-1]["ctime"]
    target(rows, "RepoSize", rid)[2:] = [history.size, history.head]
    target(rows, "RepoFileCount", rid)[2] = len(history.entries)
    return rows


def check_rows(rows, history, previous):
    rid = history.repo
    require(target(rows, "Branch", rid)[2:] == ["master", history.head], "master 未发布预期提交")
    require(target(rows, "RepoInfo", rid)[2:] == [
        v1.NAME, history.commits[-1]["ctime"], 1, 0, v1.OWNER, 0, None,
    ], "RepoInfo 未即时更新")
    if previous is None:
        # 造数阶段在首次写文件前，统计行尚不存在。
        return (any(row[1] == rid for row in rows["RepoSize"])
                and any(row[1] == rid for row in rows["RepoFileCount"])
                and published(rows, history) == rows)
    expected = published(previous, history)
    pending = {**expected, "RepoSize": previous["RepoSize"], "RepoFileCount": previous["RepoFileCount"]}
    require(rows == expected or rows == pending, "分支、库摘要或统计出现非预期变更")
    return rows == expected


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def record(api, cases, label, call, expected, mask=()):
    """保留原文中键序和转义。只对已逐字段核实的时间、提交和目录 ID 作替代。"""
    request = call["request"].copy()
    text, typed = call["text"], deepcopy(call["typed"])
    raw = json.loads(text)
    require(compact(raw) == text, f"{label} 响应字节格式不符")
    if mask:
        require(set(raw) == {"ret"}, f"{label} 读回失败")
        objects = isinstance(expected, list)
        left = raw["ret"] if objects else [raw["ret"]]
        right = typed["ret"] if objects else [typed["ret"]]
        wanted = expected if objects else [expected]
        for row, decoded, fields in zip(left, right, wanted, strict=True):
            require(api.canonical({key: row[key] for key in fields}) == api.canonical(fields),
                    f"{label} 读回字段不符")
            for key in mask:
                attr = key.replace("-", "_")
                require(api.canonical(decoded[attr]) == api.canonical(fields[key]), f"{label} 解码不符")
                row[key] = decoded[attr] = f"<{key}>"
        if request[0] == LIST:
            request[2] = "<head>"
        if request[0] == COMMIT:
            request[3] = "<head>"
    else:
        require(api.canonical(raw) == api.canonical(expected), f"{label} 原始响应不符")
    cases.append({"name": label, "method": request[0], "request": api.digest(request),
                  "raw": hashlib.sha256(compact(raw).encode()).hexdigest(), "decoded": api.digest(typed),
                  "error": raw.get("err_code")})


def dirent(entry):
    return {"obj-id": entry["id"], "obj-name": entry["name"], "mode": entry["mode"],
            "version": 1, "mtime": entry["mtime"], "size": entry.get("size", 0)}


class Session:
    def __init__(self, api, server, db, cases, history=None, rows=None):
        self.api, self.server, self.db = api, server, db
        self.cases, self.history, self.rows = cases, history, rows
        self.stats = {}
        self.frames = []
        share.cc.connect(api, server)
        api.docker("cp", HERE / "ccnet_probe.py", f"{server.container_id}:/tmp/ccnet_probe.py")

    def probe(self, requests=(), *, content=None, inspect=False):
        payload = {"pid": self.server.evidence["pid"], "requests": requests,
                   "queries": sqlite_queries() if inspect and self.db is None else {},
                   "input": content.hex() if content else None}
        response = self.server.run(HERE / "first_file_probe.py", payload) if requests or payload["queries"] else {}
        rows = mysql_rows(self.db) if inspect and self.db is not None else response.get("rows")
        calls = response.get("calls", [])
        require([c["request"] for c in calls] == [self.api.digest(req) for req in requests], "调用次数或请求次序不符")
        for call, request in zip(calls, requests):
            self.frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                                self.api.digest(call["typed"])])
            call["request"] = request
        return calls, rows

    def post(self, label, request, content=None):
        (call,), rows = self.probe([request], content=content, inspect=True)
        if self.history is None:
            self.history = v1.History(json.loads(call["text"])["ret"])
            expected = self.history.repo
        else:
            expected = 0
        record(self.api, self.cases, label, call, {"ret": expected})
        self.read_tree(label, rows, call["window"])
        if not self.history.entries:
            return
        self.read_files(label)
        self.settle(label, rows)
        self.read_totals(label)

    def read_tree(self, label, rows, window=None):
        h = self.history
        head = target(rows, "Branch", h.repo)[3]
        n = len(h.commits)
        requests = [[COMMIT, h.repo, 1, head]]
        if n:
            requests.append([LIST, h.repo, head, "/"])
        if n >= 2:
            requests.append([LIST, h.repo, head, "/docs"])
        calls, _ = self.probe(requests)
        if window is not None:
            # 仅借用本次调用中的秒值。目录项、树、提交 ID 及描述均由输入和前一版推导。
            observed = [json.loads(call["text"])["ret"] for call in calls]
            mtime = observed[1][0]["mtime"] if n else None
            file_time = None
            if n >= 2:
                name = v1.FILES[n - 2][0]
                file_time, = [e["mtime"] for e in observed[2] if e["obj-name"] == name]
            h.append(window, observed[0]["ctime"], mtime, file_time)
        check_rows(rows, h, self.rows)
        c = h.commits[-1]
        record(self.api, self.cases, label + "-commit", calls[0], {
            "id": h.head, "repo-id": h.repo, "version": 1, "root-id": c["root_id"], "ctime": c["ctime"],
            "creator": v1.ZERO, "creator-name": v1.OWNER, "desc": c["description"],
            "parent-id": c["parent_id"], "second-parent-id": None,
        }, ("id", "root-id", "ctime", "parent-id"))
        if n:
            record(self.api, self.cases, label + "-root", calls[1], [dirent(h.docs)], ("obj-id", "mtime"))
        if n >= 2:
            record(self.api, self.cases, label + "-docs", calls[2], list(map(dirent, h.entries)), ("mtime",))

    def settle(self, label, rows):
        immediate = check_rows(rows, self.history, self.rows)
        deadline = time.monotonic() + 30
        while not check_rows(rows, self.history, self.rows):
            if time.monotonic() >= deadline:
                raise TimeoutError("RepoSize 或 RepoFileCount 未追上 master")
            time.sleep(0.1)
            _, rows = self.probe(inspect=True)
        self.rows = rows
        self.stats[label] = {"immediate": immediate, "converged": True, "size": self.history.size,
                             "count": len(self.history.entries), "head": self.history.head}

    def read_files(self, label):
        h = self.history
        reads = []
        for entry in h.entries:
            oid, content = entry["id"], dict(v1.FILES)[entry["name"]]
            reads += [
                ([LOOKUP, h.repo, "/docs/" + entry["name"]], oid),
                (["seafile_get_file_size", h.repo, 1, oid], len(content)),
                (["seafile_list_file_blocks", h.repo, oid, 0, -1], v1.sha1(content) + "\n"),
            ]
        calls, _ = self.probe([r for r, _ in reads])
        for i, (call, (_, expected)) in enumerate(zip(calls, reads, strict=True)):
            record(self.api, self.cases, f"{label}-file-{i}", call, {"ret": expected})

    def read_totals(self, label):
        h = self.history
        c = h.commits[-1]
        calls, _ = self.probe([["seafile_get_repo", h.repo], ["seafile_server_repo_size", h.repo]])
        record(self.api, self.cases, label + "-repo", calls[0], {
            "id": h.repo, "store-id": h.repo, "head-cmmt-id": h.head, "root": c["root_id"],
            "last-modify": c["ctime"], "last-modified": c["ctime"], "version": 1,
            "size": h.size, "file-count": len(h.entries), "encrypted": False, "is-virtual": False,
        }, ("head-cmmt-id", "root", "last-modify", "last-modified"))
        record(self.api, self.cases, label + "-size", calls[1], {"ret": h.size})

    def failures(self):
        h = self.history
        name = v1.FILES[1][0]
        for label, index, value, message in (
            ("bad-id", 1, "invalid", "Invalid repo id"),
            ("missing-input", 2, v1.INPUT + "-missing", "Invalid input file"),
            ("bad-name", 4, "a/b", "Invalid filename"),
            ("null-user", 5, None, "Argument should not be null"),
        ):
            request = [POST, h.repo, v1.INPUT, "/docs", name, v1.OWNER]
            request[index] = value
            # 失败输入各不相同。若误落块，随后成功写不会覆盖其痕迹。
            (call,), rows = self.probe([request], content=label.encode(), inspect=True)
            record(self.api, self.cases, label, call, {"ret": -1, "err_code": 503, "err_msg": message})
            require(rows == self.rows, f"{label} 失败后数据库有变更")
            calls, _ = self.probe([[LIST, h.repo, h.head, "/docs"], [LOOKUP, h.repo, "/docs/" + name]])
            record(self.api, self.cases, label + "-docs", calls[0], list(map(dirent, h.entries)), ("mtime",))
            record(self.api, self.cases, label + "-absent", calls[1], {"ret": None})

    def write(self, label):
        name, content = v1.FILES[len(self.history.entries)]
        self.post(label, [POST, self.history.repo, v1.INPUT, "/docs", name, v1.OWNER], content)

    def read(self, label):
        _, rows = self.probe(inspect=True)
        require(rows == self.rows, f"{label} 重启或接管改变了数据库")
        self.read_tree(label, rows)
        self.read_files(label)
        self.read_totals(label)

    def wait_template(self):
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            _, rows = self.probe(inspect=True)
            for _, key, rid in rows["SystemInfo"]:
                if key == "default_repo_id" and any(b[1:3] == [rid, "master"] for b in rows["Branch"]):
                    return rid
            time.sleep(0.1)
        raise TimeoutError("原版默认模板未就绪")


def prepare(api, backend, tmp, programs, sql_dir):
    stage, root = tmp / "install", tmp / "seed"
    stage.mkdir()
    root.mkdir()
    with (api.MySQLSandbox() if backend == "mysql" else nullcontext()) as db:
        info = install(api, stage, db, sql_dir)
        with api.CServer(stage, db) as server:
            info["process"] = share.identify(api, server, backend, db, True, programs)
            session = Session(api, server, db, [])
            default = session.wait_template()
            session.post("create", ["seafile_create_repo", v1.NAME, v1.DESCRIPTION, v1.OWNER, None, 2, None, None])
            session.post("directory", ["seafile_post_dir", session.history.repo, "/", "docs", v1.OWNER])
            session.write("existing")
            server.stop_and_export(root)
        rows, other = stopped(api, root, db)
        rid = session.history.repo
        require(rows == session.rows and len(rows["Branch"]) == 2 and rid != default
                and {r[1] for r in rows["Repo"]} == {default, rid} and not rows["VirtualRepo"]
                and target(rows, "RepoHead", rid)[2] == "master"
                and target(rows, "RepoOwner", rid)[2] == v1.OWNER, "普通库或系统模板关联错误")
        template = session.history.verify(root)
        require(all(key.split("/")[1] == default for key in template), "系统模板存储归属错误")
        snapshot = db.snapshot() if db is not None else None
        info.update(cases=session.cases, storage=api.storage_manifest(root), stats=session.stats,
                    rows_sha256=api.digest(rows), other_sha256=other,
                    database_sha256=hashlib.sha256(snapshot).hexdigest() if db else share.database(api, root, db))
        return SimpleNamespace(info=info, root=root, history=session.history, rows=rows,
                               template=template, snapshot=snapshot)


def run_copy(api, backend, seed, factory, programs):
    with TemporaryDirectory(prefix="first-file-copy-") as tmp, share.cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        result = {"processes": [], "cases": [], "phases": {}}
        if db is not None:
            db.restore(seed.snapshot)
            require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == seed.info["mysql_image"],
                    "MySQL 恢复实例和造数镜像不同")
            result["mysql_uuid"] = db.query("SELECT @@server_uuid")
            require(result["mysql_uuid"] != seed.info["mysql_uuid"], "复用造数数据库")
        history, rows = deepcopy(seed.history), seed.rows
        require(stopped(api, current, db) == (rows, seed.info["other_sha256"])
                and api.storage_manifest(current) == seed.info["storage"], "未还原同一完整初始快照")
        result["input_sha256"] = api.digest([share.database(api, current, db), seed.info["storage"]])
        for phase in ("first", "restart", "takeover", "verify"):
            original = factory is None or phase in ("takeover", "verify")
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db) as server:
                result["processes"].append(share.identify(api, server, backend, db, original, programs))
                session = Session(api, server, db, result["cases"], history, rows)
                session.read(phase + "-before")
                if phase == "first":
                    session.failures()
                    session.write(phase)
                elif phase == "takeover":
                    session.write(phase)
                server.stop_and_export(after)
            # 当前核心退出并完成导出后，下一轮才可启动。每次都重验已有文件及全部历史。
            history.verify(after, seed.template)
            rows, other = stopped(api, after, db)
            require(rows == session.rows and other == seed.info["other_sha256"], f"{phase} 停服数据库不符")
            result["phases"][phase] = {
                "stats": session.stats, "storage": api.storage_manifest(after),
                "frames_sha256": api.digest(session.frames), "docs": history.docs["id"],
                "rows_sha256": api.digest(rows), "head": history.head,
                "parent": history.commits[-1]["parent_id"], "root": history.commits[-1]["root_id"],
            }
            current = after
        return result


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "基线版本或数据库后端不符")
    programs = {}
    with TemporaryDirectory(prefix="first-file-") as tmp:
        seed = prepare(api, backend, Path(tmp), programs, sql_dir)
        copies = [run_copy(api, backend, seed, None, programs) for _ in range(2)]
        identity = {"backend": backend, "container": seed.info["process"]["container"]}
        digest = share.cc.compare(api, copies, identity)
        if candidate is not None:
            copies.append(run_copy(api, backend, seed, candidate, programs))
            share.cc.compare(api, copies, identity)
        return {"backend": backend, "candidate_checked": candidate is not None,
                "c_revision": api.REVISION, "client": share.CLIENT, "programs": programs, "source": seed.info,
                "sha256": digest, "calls": len(copies[0]["cases"]), "cases": copies[0]["cases"],
                "files": [{"size": len(data), "sha256": hashlib.sha256(data).hexdigest(),
                           "block_id": v1.sha1(data), "file_id": v1.sha1(v1.fs_bytes(v1.file_object(data)))}
                          for _, data in v1.FILES],
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
