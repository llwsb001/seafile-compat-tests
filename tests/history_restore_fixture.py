"""以同端 C 造出普通库历史，逐步对照整库、文件和目录恢复及 C 接管。"""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import runpy
import shutil
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
changes = SimpleNamespace(**runpy.run_path(str(HERE / "file_changes_fixture.py")))
sql = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_rows.py")))
paths, first, v1, require = changes.paths, changes.first, changes.v1, changes.require
share, cc, target = paths.share, paths.cc, first.target
# 私有 run_path 命名空间沿用回收站的主键、自增计数和停服校验。
first.TABLES.update(sql.first.TABLES)
REPO, FILE, DIR = "seafile_revert_on_server", "seafile_revert_file", "seafile_revert_dir"
LIMIT, STATUS, SHARE = "set_repo_history_limit", "set_repo_status", "seafile_add_share"
READER, OUTSIDER = "reader@example.test", "outsider@example.test"
V8 = {
    "repo-revert": "0efd398d3fbbf9a8eccbd3546926e140ea23af735b5dc6585111853da9b568ff",
    "file-restore": "a3dc9344ee06d7ac7ac55b24da4bf038ec594c2954fad904035d342e8503718e",
}
# 原版造数时每个有内容的文件都使用不同的块。新版本以空文件占用旧名。
v1.FILES += tuple((name, ("历史数据 " + name + "\n").encode()) for name in (
    "outside.txt", "existing.txt", "notes.txt", "README", "child.txt", "recovered.txt", "after-base.txt", "blocked",
))


def seed_steps():
    prefix = "seed-old-"

    def add(method, path, user=v1.OWNER):
        parent, _, leaf = path.rpartition("/")
        return paths.Step(prefix + path, method, parent or "/", leaf, path, user=user)

    yield add(first.POST, "/outside.txt")
    yield add(paths.DIR, "/work")
    for name in ("existing.txt", "notes.txt", "README"):
        yield add(first.POST, "/work/" + name, paths.WRITER)
    yield add(paths.EMPTY, "/work/zero.bin")
    yield add(paths.DIR, "/work/archive")
    yield add(first.POST, "/work/archive/child.txt")
    yield add(paths.DIR, "/work/archive/empty")
    yield add(paths.DIR, "/work/folder")
    yield add(paths.EMPTY, "/work/folder/leaf")
    for name in ("blocked", "missing", "gone"):
        yield paths.Step("seed-" + name, paths.PARENTS, "/", name + "/nest", "/" + name + "/nest")
        if name == "gone":
            yield add(paths.DIR, "/gone/nest/empty")
        else:
            yield add(first.POST, "/" + name + "/nest/recovered.txt")
    yield changes.Change("remove-old", changes.DELETE, ("/", '["work","missing","gone","blocked"]'),
                         'Deleted "work" and 3 more files', ("/work", "/missing", "/gone", "/blocked"))
    prefix = "seed-"
    yield add(first.POST, "/blocked")
    yield add(paths.DIR, "/work")
    for name in ("existing.txt", "archive", "notes (2).txt"):
        yield add(paths.EMPTY, "/work/" + name)
    for name in ("notes.txt", "notes (1).txt", "README", "folder"):
        yield add(paths.DIR, "/work/" + name)
    yield add(first.POST, "/after-base.txt")


@dataclass(frozen=True)
class Restore:
    name: str
    method: str
    source: str | None
    path: str | None = None
    user: str | None = v1.OWNER
    # 独立指定结果路径，整库成功用 /，无新提交用 None。
    output: str | None = None
    error: tuple | None = None
    result: int = 0
    parents: bool = False
    repo: str | None = None

    @property
    def publishes(self):
        return self.output is not None

    @property
    def scheduled(self):
        return self.result == 0 and self.error is None

    def request(self, h):
        source = self.source
        if source == "current":
            source = h.head
        elif source in h.versions:
            source = h.versions[source][0]["commit_id"]
        return [self.method, self.repo if self.repo is not None else h.repo, source,
                *([] if self.method == REPO else [self.path]), self.user]

    def expected(self):
        if self.error:
            return {"ret": -1, "err_code": self.error[0], "err_msg": self.error[1]}
        return {"ret": self.result}


def partial_restore():
    return Restore("empty-parent-error", FILE, "old", "/blocked/nest/recovered.txt",
                   output="/blocked", error=(500, "internal error"))


def frozen():
    return {name: cc.frozen(f"v8/{name}.json", digest)["profiles"] for name, digest in V8.items()}


def profile_steps(profiles, key):
    profile = profiles["repo-revert" if key == "owner-rollback" else "file-restore"][key]
    symbols = profile["symbols"]
    sources = {"$missing": "1" * 40, "$base": "base", symbols.get("before"): "current",
               symbols.get("old_commit"): "old"}
    errors = {
        "Reject wrong-length commit": (503, "Bad arguments"),
        "Missing history does not advance head": (500, "Commit doesn't exist"),
        "invalid-source-commit": (503, "Invalid commit"),
        "malformed-source-id": (503, "Invalid commit id"),
        "missing-dir-in-source": (503, "Invalid dir"),
        "missing-entry-in-source": (503, "failed to get dirent"),
        "root-is-not-a-restorable-dirent": (503, "Invalid dir"),
        "conflicting-current-ancestor-preserves-head": (500, "internal error"),
    }
    outputs = {
        "Owner reverts to the original root": "/",
        "restore-newer-same-name-file-overwrites": "/work/existing.txt",
        "restore-legacy-empty-file": "/work/zero.bin",
        "named-directory-conflicts-resolve-by-extension-and-suffix": "/work/notes (2).txt",
        "extensionless-file-conflict": "/work/README (1)(null)",
        "restore-whole-directory-alongside-same-name-file": "/work/archive (1)",
        "restore-file-recreates-all-missing-parents": "/missing/nest/recovered.txt",
        "private-Go-RPC-retains-existing-read-only-guard": "/work/zero.bin",
        "private-Go-RPC-retains-existing-write-grant-guard": "/work/zero.bin",
    }
    for row in profile["steps"]:
        name, request = row["name"], row["request"]
        method = request[0]
        if method not in (REPO, FILE, DIR):
            yield name, request
            continue
        source = sources.get(request[2], request[2])
        user = v1.OWNER if request[-1] == "$owner" else request[-1]
        mismatch = name in ("file-rpc-does-not-restore-directory", "directory-rpc-does-not-restore-file")
        # readonly/no_grant 的 v8 标签描述 Go 私有守卫，这里只对照原版 C 的成功写入。
        yield Restore(key if key in ("readonly", "no_grant") else name, method, source,
                      None if method == REPO else request[3], user, outputs.get(name), errors.get(name),
                      result=-1 if mismatch else 0, parents=key == "recreate_parents")


def boundaries():
    for label, method in (("repo", REPO), ("file", FILE), ("dir", DIR)):
        yield Restore(label + "-null", method, "old", "/", user=None, repo="bad", error=(503, "Bad arguments"))
        yield Restore(label + "-bad-id", method, "old", "/", repo="z" * 36, error=(503, "Invalid repo id"))
        yield Restore(label + "-bad-commit", method, "x" * 40, "/", error=(503, "Invalid commit id"))
        yield Restore(label + "-missing-repo", method, "old", "/", repo=paths.MISSING,
                      error=(500, "No such repo") if method == REPO else (503, "Invalid repo"))
        if method == REPO:
            continue
        yield Restore(label + "-null-path", method, "old", None, error=(503, "Bad arguments"))
        yield Restore(label + "-empty", method, "old", "", error=(503, "Invalid dir"))
    yield Restore("file-root", FILE, "old", "/", error=(503, "Invalid dir"))
    yield Restore("dir-current", DIR, "current", "/absent")
    yield Restore("dir-missing-commit", DIR, "f" * 40, "/work", error=(503, "Invalid commit"))


def stamp_text(stamp):
    # 锁定的 Linux 容器以 UTC 运行。不能使用宿主机时区或回放时刻代替旧提交时间。
    return datetime.fromtimestamp(stamp, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


class History(changes.History):
    def __init__(self, seed):
        super().__init__(seed)
        self.versions = {}

    def remember(self, label):
        self.versions[label] = self.commits[-1], deepcopy(self.tree)

    def restore(self, step):
        if step.source == "current":
            self.remember("current")
        if step == partial_restore():
            # blocked 是零 ID 的普通文件。C 的 mkdir 仍向其下写入 nest，
            # 但随后的目录查找要求 blocked 为目录，恢复因而报错。
            require(self.tree[()]["blocked"]["id"] == v1.ZERO and self.tree[()]["blocked"]["size"] == 0,
                    "空文件挡路的前置条件不符")
            return 'Added directory "blocked/nest"', [("blocked",)]
        commit, tree = self.versions[step.source]
        when = stamp_text(commit["ctime"])
        if step.method == REPO:
            self.tree = deepcopy(tree)
            return f"Reverted repo to status at {when}.", []
        origin = changes.parts(step.path.rstrip("/"))
        dest = changes.parts(step.output)
        entry = tree[origin[:-1]][origin[-1]]
        require(("size" in entry) == (step.method == FILE), "来源类型不符")
        self.tree[dest[:-1]][dest[-1]] = {**entry, "name": dest[-1]}
        if step.method == FILE:
            desc = f'Reverted file "{origin[-1]}" to status at {when}'
        else:
            desc = f'Recovered deleted directory "{origin[-1]}"'
            for path, entries in tree.items():
                if path[:len(origin)] == origin:
                    self.tree[dest + path[len(origin):]] = deepcopy(entries)
        return desc, [dest[:i] for i in range(len(dest) - 1, 0, -1)]

    def plan_tree(self, step):
        if not isinstance(step, Restore):
            return super().plan_tree(step)
        self.desc, self.times = self.restore(step)
        return set(self.tree), self.times

    def append_path(self, step, window, ctime, stamps, added):
        if not isinstance(step, Restore):
            return super().append_path(step, window, ctime, stamps, added)
        times = [window[0], *stamps, ctime, window[1]]
        require(all(type(t) is int and t > 0 for t in times) and times == sorted(times),
                f"{step.name} 祖先或提交时间不在调用窗口内")
        for path, stamp in zip(self.times, stamps, strict=True):
            self.tree[path[:-1]][path[-1]]["mtime"] = stamp
        if step == partial_restore():
            # 目录遍历不会进入普通文件。从窗口内独立推导 nest 的原文和 ID，
            # 必须恰好有一个匹配，再以普通文件的原模式、大小和修改者重算根。
            candidates = []
            for t in range(window[0], stamps[0] + 1):
                entry = {"id": v1.ZERO, "mode": 0o40000, "mtime": t, "name": "nest"}
                data = v1.fs_bytes({"dirents": [entry], "type": 3, "version": 1})
                oid = v1.sha1(data)
                key = f"fs/{self.repo}/{oid[:2]}/{oid[2:]}"
                if key in added or key in self.objects:
                    candidates.append(data)
            require(len(candidates) == 1, "空文件指向的异常目录缺失或重复")
            self.tree[()]["blocked"]["id"] = self.store("fs", candidates[0])
        self.entries = []
        for p in sorted(self.tree, key=len, reverse=True):
            entries = paths.ordered(self.tree[p])
            self.entries.extend(e for e in entries if "size" in e)
            oid = self.directory(entries) if entries else v1.ZERO
            if p:
                self.tree[p[:-1]][p[-1]]["id"] = oid
        if step.method == REPO:
            require(oid == self.versions[step.source][0]["root_id"], "整库回退未复用历史根")
        self.append_commit(step, oid, self.desc, ctime)
        require(self.head not in {c["commit_id"] for c in self.commits[:-1]}, "本组请求不应发生同秒提交碰撞")


def record_change(api, cases, name, request, call, expected, current=False):
    require(call["request"] == api.digest(request), f"{name} 写请求不符")
    require(call["text"] == first.compact(expected), f"{name} 响应原文不符")
    decoded = {"error": expected["err_msg"]} if "err_code" in expected else expected
    require(api.canonical(call["typed"]) == api.canonical(decoded), f"{name} 原版客户端解码不符")
    if current:
        request = [*request[:2], "<current>", *request[3:]]
    first.record(api, cases, name, {**call, "request": request}, expected)


def added_commits(added, repo):
    return [path.replace("/", "") for key in added if (path := key.removeprefix(f"commits/{repo}/")) != key]


class Session(paths.Session):
    def __init__(self, api, server, db, history, rows, counters):
        super().__init__(api, server, db, history, rows)
        self.counters = counters
        self.added = {}
        self.prefetched = None
        api.docker("cp", HERE / "empty_paths_probe.py", f"{server.container_id}:/tmp/empty_paths_probe.py")

    def change(self, name, request, expected, *, content=None, current=False):
        response = self.server.run(HERE / "history_restore_probe.py", {
            "pid": self.server.evidence["pid"], "requests": [request], "input": content,
            "queries": first.sqlite_queries() if self.db is None else {},
        })
        rows = first.mysql_rows(self.db) if self.db is not None else response["rows"]
        call, = response["calls"]
        self.frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                            self.api.digest(call["typed"])])
        record_change(self.api, self.cases, name, request, call, expected, current)
        require(name not in self.added, f"{name} 变更名称重复")
        self.added[name] = {kind: sum(key.startswith(kind + "/") for key in response["added"])
                            for kind in ("commits", "fs", "blocks")}
        return rows, call["window"], response["added"]

    def policy(self, name, method, *args):
        repo = self.history.repo
        rows, _, added = self.change(name, [method, repo, *args], {"ret": 0})
        if method == STATUS:
            target(self.rows, "RepoInfo", repo)[7] = args[0]
        else:
            table = {SHARE: "SharedRepo", LIMIT: "RepoHistoryLimit"}[method]
            require(not self.rows[table], f"{table} 非空")
            sql.insert(self.rows, self.counters, table, repo, *args)
        require(rows == self.rows and not added, f"{name} 策略、授权或对象变化不符")
        self.drained(name)

    def parents(self, step, rows, window, added):
        # 一次恢复可能先独立提交 mkdir。用其提交读取中间目录项，时间取自本次调用窗口。
        h, name = self.history, step.name + "-mkdir"
        head = target(rows, "Branch", h.repo)[3]
        commits = added_commits(added, h.repo)
        require(len(commits) == 2 and head in commits, f"{name} 应有两个新提交")
        parent, = [oid for oid in commits if oid != head]
        # v8 先读最终根与提交，再依次消费 mkdir 和 restore 事件。
        if step.method == FILE:
            root_name, commit_name = self.parent_reads
            (root, final), _ = self.probe([["seafile_get_dir_id_by_path", h.repo, "/"],
                                          [first.COMMIT, h.repo, 1, head]])
            result = json.loads(final["text"])["ret"]
            oid = result["root-id"]
            require(root["text"] == first.compact({"ret": oid}) and root["typed"] == {"ret": oid}
                    and result["id"] == head and result["parent-id"] == parent, "补父后根或父链不符")
            # 最终树及时间在 read_tree 逐字段复算。本次预读还要与那次原文和解码逐字相同。
            self.prefetched = final
            value = {"ret": "<root>"}
            first.record(self.api, self.cases, root_name,
                         {**root, "text": first.compact(value), "typed": value}, value)
            first.record(self.api, self.cases, commit_name, final, {
                "id": head, "root-id": oid, "parent-id": parent, "ctime": result["ctime"],
            }, ("id", "root-id", "parent-id", "ctime"))
        path = changes.parts(step.output)[:-1]
        mkdir = paths.Step(name, paths.PARENTS, "/", "/".join(path), paths.listing(path), user=step.user)
        requests = [[first.COMMIT, h.repo, 1, parent]]
        requests += [[first.LIST, h.repo, parent, paths.listing(path[:i])] for i in range(len(path))]
        (commit, *calls, notice), _ = self.probe([*requests, paths.POP])
        stamps = []
        for part, call in zip(path, calls, strict=True):
            entries = json.loads(call["text"])["ret"]
            stamp, = [e["mtime"] for e in entries if e["obj-name"] == part]
            stamps.append(stamp)
        ctime = json.loads(commit["text"])["ret"]["ctime"]
        h.append_path(mkdir, window, ctime, stamps, added)
        require(h.head == parent, f"{name} 父提交 ID 不符")
        c = h.commits[-1]
        first.record(self.api, self.cases, name + "-commit", commit, {
            "id": parent, "repo-id": h.repo, "version": 1, "root-id": c["root_id"], "ctime": ctime,
            "creator": v1.ZERO, "creator-name": step.user, "desc": c["description"],
            "parent-id": c["parent_id"], "second-parent-id": None,
        }, ("id", "root-id", "ctime", "parent-id"))
        for i, call in enumerate(calls):
            entries = list(map(first.dirent, paths.ordered(h.tree[path[:i]])))
            first.record(self.api, self.cases, name + "-list-" + str(i), call, entries, ("obj-id", "mtime"))
        stamp = paths.event(self.api, self.cases, name, notice, h, window)
        self.updates.append({"name": name, "method": paths.PARENTS, "head": parent, "parent": c["parent_id"],
                             "root": c["root_id"], "ctime": ctime, "event_ctime": stamp})
        # 第二次写入不能早于 mkdir 事件。中间发布没有独立的 RPC 或统计调度。
        return [stamp, window[1]]

    def probe(self, requests=(), **kwargs):
        calls, rows = super().probe(requests, **kwargs)
        if self.prefetched is not None:
            before = self.prefetched
            for call in calls:
                if call["request"] == before["request"]:
                    require((before["text"], before["typed"]) == (call["text"], call["typed"]),
                            "补父恢复提交前后读取不一致")
                    self.prefetched = None
        return calls, rows

    def write(self, step):
        h = self.history
        restore = isinstance(step, Restore)
        request = step.request(h if restore else h.repo)
        content = dict(v1.FILES)[step.leaf].hex() if step.method == first.POST else None
        rows, window, added = self.change(step.name, request, step.expected(), content=content,
                                          current=restore and step.source == "current")
        before = set(h.objects)
        if step.publishes:
            if restore and step.parents:
                window = self.parents(step, rows, window, added)
            self.read_tree(step.name, rows, step, window, added)
            require(self.prefetched is None, "缺少补父恢复提交复核")
            self.settle(step, rows)
            self.read_totals(step.name)
        else:
            if step.scheduled:
                self.settle(step, rows)
            else:
                require(rows == self.rows, f"{step.name} 失败后业务表改变")
            self.drained(step.name)
        require(sorted(h.objects.keys() - before) == added, f"{step.name} 新增对象集合不符")

    def read_totals(self, label):
        first.Session.read_totals(self, label)
        repo = self.history.repo
        (call,), rows = self.probe([["get_repo_status", repo]], inspect=True)
        first.record(self.api, self.cases, label + "-status", call, {"ret": target(self.rows, "RepoInfo", repo)[7]})
        require(rows == self.rows, f"{label} 统计、摘要或其它表在回读时改变")

    def historical(self, label, version, path):
        h = self.history
        c, tree = h.versions[version]
        entries = paths.ordered(tree[changes.parts(path) if path != "/" else ()])
        (call,), _ = self.probe([[first.LIST, h.repo, c["commit_id"], path]])
        first.record(self.api, self.cases, label, call, list(map(first.dirent, entries)), ("obj-id", "mtime"))

    def read(self, label):
        super().read(label)
        h = self.history
        requests = [["check_permission", h.repo, user] for user in (v1.OWNER, READER, OUTSIDER)]
        requests += [["get_repo_history_limit", h.repo]]
        calls, _ = self.probe(requests)
        expected = ["rw", "r", None, 0 if self.rows["RepoHistoryLimit"] else -1]
        for i, (call, value) in enumerate(zip(calls, expected, strict=True)):
            first.record(self.api, self.cases, f"{label}-policy-{i}", call, {"ret": value})
        self.historical(label + "-original", "old", "/work")
        self.historical(label + "-archive", "old", "/work/archive")
        self.historical(label + "-updated", "updated", "/")

    def profile_read(self, name, request):
        h = self.history
        if request[0] == first.LIST:
            self.historical(name, request[2][1:], request[3])
        elif request[0] == first.LOOKUP:
            path = changes.parts(request[2])
            (call,), _ = self.probe([[first.LOOKUP, h.repo, request[2]]])
            first.record(self.api, self.cases, name, call, {"ret": h.tree[path[:-1]][path[-1]]["id"]})
        elif request[0] == LIMIT:
            self.policy(name, LIMIT, request[2])
        elif request[0] == paths.EMPTY:
            self.write(paths.Step(name, paths.EMPTY, request[2], request[3], "/" + request[3]))
        else:
            raise ValueError(f"未覆盖的 v8 请求 {name}")

    def phase(self, phase, profiles):
        self.read(phase + "-before")
        repo = profiles["repo-revert"]["owner-rollback"]
        files = profiles["file-restore"]
        if phase in ("restart", "takeover"):
            key = "after_restart" if phase == "restart" else "after_c_handoff"
            for profile in (files["ordinary"], files["recreate_parents"], repo):
                for item in profile.get(key, []):
                    self.profile_read(item["name"], item["request"])
        if phase == "takeover":
            self.write(paths.Step("c-continues", first.POST, "/docs", v1.FILES[2][0], "/docs/a-C.txt"))
        if phase != "first":
            return
        for step in boundaries():
            self.write(step)
        self.write(Restore("repo-current-reader", REPO, "current", user=READER, output="/"))
        # 对照 v8 的非空 blocked。空文件挡路会报错，但仍提交一次 mkdir。
        self.write(changes.Change("remove-blocked", changes.DELETE, ("/", '["blocked"]'),
                                  'Deleted "blocked"', ("/blocked",)))
        self.write(paths.Step("empty-blocked", paths.EMPTY, "/", "blocked", "/blocked"))
        self.write(partial_restore())
        self.write(Restore("restore-after-error", REPO, "updated", user=OUTSIDER, output="/"))
        parent_reads = files["recreate_parents"]["steps"][1:3]
        require([s["request"][0] for s in parent_reads] == ["seafile_get_dir_id_by_path", first.COMMIT],
                "v8 补父回读请求不符")
        self.parent_reads = [s["name"] for s in parent_reads]
        for key in ("owner-rollback", "ordinary", "recreate_parents"):
            for step in profile_steps(profiles, key):
                if isinstance(step, Restore):
                    self.write(step)
                    if step.method == REPO and step.publishes:
                        self.history.remember("reverted")
                else:
                    name, request = step
                    # 发布时逐条消费 v8 自动事件，并用额外一次空读排除重复事件。
                    if request[0] != "pop_event" and name not in self.parent_reads:
                        self.profile_read(name, request)
        self.write(Restore("directory-name-conflict", DIR, "old", "/work/folder", READER, "/work/folder (1)"))
        self.write(Restore("directory-parents", DIR, "old", "/gone/nest/empty", OUTSIDER,
                           "/gone/nest/empty", parents=True))
        for key, user in (("readonly", v1.OWNER), ("no_grant", READER)):
            self.write(changes.Change(key + "-remove-zero", changes.DELETE, ("/work", '["zero.bin"]'),
                                      'Deleted "zero.bin"', ("/work/zero.bin",), user=user))
            self.policy(key + "-set-status", STATUS, int(key == "readonly"))
            self.read_totals(key + "-before")
            step, = profile_steps(profiles, key)
            self.write(step)


def restore_db(api, seed, db):
    if db is None:
        return {}
    db.restore(seed.snapshot)
    uuid = db.query("SELECT @@server_uuid")
    require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == seed.info["mysql_image"]
            and uuid != seed.info["mysql_uuid"], "MySQL 镜像不符或复用了造数实例")
    return {"mysql_uuid": uuid}


def seed_api(api):
    # 共享的首次写入夹具在发出 post_file 后立刻持有 SQLite 读锁。
    # 只替换本场景的这一次取样，仍用原版启动、相同的客户端、SQL 和 30 秒收敛检查。
    class SeedServer(api.CServer):
        def run(self, script, payload, timeout=90):
            if script.name == "first_file_probe.py" and payload.get("input") and payload.get("queries"):
                require(payload["requests"][0][0] == first.POST, "首次文件造数请求不符")
                for name in ("first_file_probe.py", "repo_create_probe.py", "empty_paths_probe.py"):
                    api.docker("cp", HERE / name, f"{self.container_id}:/tmp/{name}")
                script = HERE / "history_restore_probe.py"
            return super().run(script, payload, timeout=timeout)

    return SimpleNamespace(**{**vars(api), "CServer": SeedServer})


def prepare(api, backend, tmp, programs, sql_dir):
    initial = first.prepare(seed_api(api) if backend == "sqlite" else api, backend, tmp, programs, sql_dir)
    root = tmp / "history"
    root.mkdir()
    with cc.sandbox(api, initial.snapshot) as db:
        info = {"initial": initial.info, **restore_db(api, initial, db)}
        if db:
            info["mysql_image"] = initial.info["mysql_image"]
        rows, other, counters = sql.stopped(api, initial.root, db)
        require(rows == initial.rows and api.storage_manifest(initial.root) == initial.info["storage"],
                "扩展历史前未还原普通库")
        h = History(initial.history)
        with api.CServer(initial.root, db) as server:
            info["process"] = share.identify(api, server, backend, db, True, programs)
            session = Session(api, server, db, h, rows, counters)
            for step in seed_steps():
                if step.name == "remove-old":
                    h.remember("old")
                if step.name == "seed-/after-base.txt":
                    h.remember("base")
                session.write(step)
            h.remember("updated")
            session.policy("grant-reader", SHARE, v1.OWNER, READER, "r")
            server.stop_and_export(root)
        h.verify(root, initial.template)
        require(sql.stopped(api, root, db) == (session.rows, other, counters), "原版造数停服后行、模式或主键不符")
        snapshot = db.snapshot() if db else None
        info.update(storage=api.storage_manifest(root), head=h.head, rows_sha256=api.digest(session.rows),
                    other_sha256=other, counters_sha256=api.digest(counters), cases=session.cases,
                    stats=session.stats, updates=session.updates, added=session.added,
                    frames_sha256=api.digest(session.frames),
                    versions={name: c["commit_id"] for name, (c, _) in h.versions.items()})
        return SimpleNamespace(info=info, root=root, history=h, rows=session.rows, template=initial.template,
                               snapshot=snapshot, counters=counters)


def run_copy(api, backend, seed, factory, programs, profiles):
    with TemporaryDirectory(prefix="restore-copy-") as tmp, cc.sandbox(api, seed.snapshot) as db:
        current = Path(tmp) / "input"
        shutil.copytree(seed.root, current)
        result = {"processes": [], "cases": [], "phases": {}, **restore_db(api, seed, db)}
        rows, other, counters = sql.stopped(api, current, db)
        require((rows, other, counters) == (seed.rows, seed.info["other_sha256"], seed.counters)
                and api.storage_manifest(current) == seed.info["storage"], "未还原相同的停服快照")
        result["input_sha256"] = api.digest([rows, other, counters, seed.info["storage"]])
        h = deepcopy(seed.history)
        for phase in paths.PHASES:
            original = factory is None or phase in ("takeover", "verify")
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db) as server:
                result["processes"].append(share.identify(api, server, backend, db, original, programs))
                require(api.docker("inspect", "--format", "{{.Image}}", server.container_id) == programs["image"],
                        "实际服务镜像不符")
                session = Session(api, server, db, h, rows, counters)
                session.phase(phase, profiles)
                server.stop_and_export(after)
            h.verify(after, seed.template)
            rows, schema, keys = sql.stopped(api, after, db)
            require((rows, schema, keys) == (session.rows, other, counters), f"{phase} 停服行、模式或主键不符")
            result["cases"].extend({**case, "phase": phase} for case in session.cases)
            result["phases"][phase] = {
                "stats": session.stats, "updates": session.updates, "added": session.added,
                "storage": api.storage_manifest(after),
                "frames_sha256": api.digest(session.frames), "rows_sha256": api.digest(rows),
                "other_sha256": other, "counters_sha256": api.digest(counters),
                "head": h.head, "parent": h.commits[-1]["parent_id"], "root": h.commits[-1]["root_id"],
            }
            current = after
        return result


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "原版或数据库后端不符")
    programs, profiles = {}, frozen()
    with TemporaryDirectory(prefix="history-restore-") as tmp:
        seed = prepare(replay, backend, Path(tmp), programs, sql_dir)
        copies = [run_copy(replay, backend, seed, None, programs, profiles) for _ in range(2)]
        identity = {"backend": backend, "container": seed.info["process"]["container"]}
        digest = cc.compare(replay, copies, identity)
        if candidate is not None:
            copies.append(run_copy(replay, backend, seed, candidate, programs, profiles))
            cc.compare(replay, copies, identity)
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": paths.create.CLIENT_SHA256,
                "programs": programs, "source": seed.info, "sha256": digest, "v8_sha256": V8,
                "calls": len(copies[0]["cases"]), "cases": copies[0]["cases"],
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
