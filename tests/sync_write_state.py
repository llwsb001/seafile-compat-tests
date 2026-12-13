"""按冻结上传的字节推导分支、对象、两次发布和停服后的数据库。"""

from base64 import b64decode
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import zlib

HERE = Path(__file__).resolve().parent
plans = SimpleNamespace(**runpy.run_path(str(HERE / "sync_write_plan.py")))
form = SimpleNamespace(**runpy.run_path(str(HERE / "multipart_fixture.py")))
require, target = plans.require, form.rows.target
LAST = "LastGCID"


def path(kind, repo, oid):
    return f"{kind}/{repo}/{oid[:2]}/{oid[2:]}"


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def files(api, root):
    base = root / "seafile-data/storage"
    result = {}
    for p in base.rglob("*"):
        require(not p.is_symlink(), "存储中不应出现符号链接")
        if not p.is_dir():
            require(p.is_file(), "存储中有未知类型对象")
            result[p.relative_to(base).as_posix()] = api.file_sha256(p)
    return result


def normalize(rows, issued):
    sync = form.rows.sync
    sync.normalize(rows, issued)
    aliases = {v: k for k, v in issued.items()}
    for entry in rows.get(LAST, []):
        require(entry[2] in aliases, "LastGCID 未引用本副本签发的同步令牌")
        entry[2] = aliases[entry[2]]
    return rows


class State:
    def __init__(self, api, root, db, symbols):
        # 每份副本单独载入表清单。SQLite 没有 LastGCID，MySQL 在库内先对 client_id 取摘要。
        self.sync = SimpleNamespace(**runpy.run_path(str(HERE / "sync_access_rows.py")))
        if db is not None:
            self.sync.sql.first.TABLES[LAST] = "repo_id,SHA2(client_id,256),gc_id"
        self.rows, self.other, self.keys = self.sync.sql.stopped(api, root, db)
        self.s, self.repo, self.head = symbols, symbols["repo"], symbols["base"]
        self.window = None
        self.merge = None
        self.objects, self.rest = {}, {}
        for key, sha in files(api, root).items():
            (self.objects if key.split("/")[1] == self.repo else self.rest)[key] = sha
        base = path("commits", self.repo, self.head)
        require(set(self.objects) == {base} and self.rest
                and target(self.rows, "Branch", self.repo)[2:] == ["master", self.head]
                and target(self.rows, "RepoOwner", self.repo)[2] == symbols["owner"]
                and not any(row[1] == self.repo for t in form.rows.STATS for row in self.rows[t])
                and not self.rows.get(LAST) and not self.rows[self.sync.USERS] and not self.rows[self.sync.PEERS],
                "权限快照的初始提交、统计或同步记录不符")
        raw = (root / "seafile-data/storage" / base).read_bytes()
        require(plans.objects.commit_id(raw) == self.head and json.loads(raw)["root_id"] == form.rows.v1.ZERO,
                "未从原版冻结的空库开始")

    def put(self, kind, oid, content):
        key, sha = path(kind, self.repo, oid), digest(content)
        require(self.objects.setdefault(key, sha) == sha, "重传不能改变已保存的对象")

    def receive(self, step):
        name = step["name"]
        raw = b64decode(step["http"].get("body_base64", ""), validate=True)
        if name in ("left-put-commit", "right-put-commit", "retry-commit-on-restart"):
            self.put("commits", plans.objects.commit_id(raw), raw)
            if LAST in self.rows and not self.rows[LAST]:
                self.sync.sql.insert(self.rows, self.keys, LAST, self.repo, "token", None)
        elif name in ("left-recv-fs", "right-recv-fs", "retry-fs-transfer", "retry-fs-on-restart",
                      "interrupted-fs-transfer"):
            for oid, payload in plans.frames(raw, interrupted=name == "interrupted-fs-transfer"):
                self.put("fs", oid, payload)
        elif name in ("left-put-block", "right-put-block", "duplicate-left-block"):
            self.put("blocks", hashlib.sha1(raw).hexdigest(), raw)

    def publish(self, kind, record):
        s, rid = self.s, self.repo
        if LAST in self.rows:
            require(len(self.rows[LAST]) == 1, "发布前缺少本客户端的 GC 记录")
            self.rows[LAST].clear()
        if kind == "left":
            require(self.head == s["base"], "首次发布未从初始分支快进")
            self.head, stamp, size, count = s["left_commit_id"], s["left_mtime"], s["left_size"], 1
            for table, values in (("RepoSize", [size, self.head]), ("RepoFileCount", [count])):
                self.sync.sql.insert(self.rows, self.keys, table, rid, *values)
        else:
            require(kind == "merge" and self.head == s["left_commit_id"], "第二次发布的合并基点不符")
            self.window = record["window"]
            stamp = self.sync.sql.in_window(record["merge"]["ctime"], self.window)
            self.merge = plans.expected_merge(s, stamp)
            require(record["merge"] == self.merge, "合并提交的父引用、描述、冲突或根目录不符")
            self.head, size, count = self.merge["commit_id"], s["left_size"] + s["right_size"], 2
            self.put("commits", self.head, json.dumps(self.merge, ensure_ascii=False).encode())
            self.put("fs", s["merge_root_id"], zlib.compress(form.rows.v1.fs_bytes(plans.merged_root(s))))
            target(self.rows, "RepoSize", rid)[2:] = [size, self.head]
            target(self.rows, "RepoFileCount", rid)[2] = count
        target(self.rows, "Branch", rid)[3] = self.head
        target(self.rows, "RepoInfo", rid)[3] = stamp
        return {"head": self.head, "ctime": stamp, "size": size, "count": count}

    def stable(self, api):
        rows, objects = deepcopy(self.rows), self.objects.copy()
        if self.merge:
            target(rows, "RepoInfo", self.repo)[3] = "$ctime"
            target(rows, "Branch", self.repo)[3] = target(rows, "RepoSize", self.repo)[3] = "$merge"
            del objects[path("commits", self.repo, self.head)]
            objects["$merge"] = api.digest(dict(self.merge, commit_id="$merge", ctime="$ctime"))
        return {"rows_sha256": api.digest(rows), "objects_sha256": api.digest(objects),
                "objects": len(objects), "counters_sha256": api.digest(self.keys),
                "last_gc": len(rows[LAST]) if LAST in rows else None}

    def apply(self, api, server, db, batch, report, result):
        before = deepcopy(self.rows)
        for step in batch:
            name = step["name"]
            if step.get("rpc", [None])[0] == plans.ISSUE:
                self.sync.sql.insert(self.rows, self.keys, self.sync.USERS, step["capture"], self.repo, self.s["owner"])
            if "http" in step:
                self.receive(step)
                record = report["http"][name]
                if "publish" in step:
                    result["writes"][name] = self.publish(step["publish"], record)
                require(record["head"] == self.head, f"{name} 发布时机或分支不符")
        require(report["head"] == self.head and report["merge_window"] == self.window, "批次分支或时间窗不符")
        actual = report["objects"]
        changed = sorted({k.split("/")[0] for k in self.objects.keys() | actual.keys()
                          if actual.get(k) != self.objects.get(k)})
        require(not changed, f"活跃对象字节或落盘时机不符 {changed}")
        observed = self.sync.fingerprint_rows(self.sync.sql.first.mysql_rows(db)) if db else report["rows"]
        normalize(observed, result["issued"])
        result["stat_polls"][name] = form.rows.settle(server, db, observed, self.rows, before)
        report["cases"][-1]["checkpoint"] = self.stable(api)
        result["disk"][name] = api.digest(actual)

    def export(self, api, root, db, issued):
        rows, other, counters = self.sync.sql.stopped(api, root, db)
        normalize(self.sync.fingerprint_rows(rows), issued)
        require((rows, other, counters) == (self.rows, self.other, self.keys),
                "停服后主键、统计、业务行或模式不符")
        stored = files(api, root)
        require(stored == self.rest | self.objects, "停服后原有库或目标库对象不符")
        return {**self.stable(api), "other_sha256": other, "head": self.head,
                "storage_sha256": api.digest(stored), "disk_sha256": api.digest(self.objects),
                "actual_rows_sha256": api.digest(rows)}
