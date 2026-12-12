"""根据容器中的实际遍历顺序，从模板原文和写入时间逐级复算历史。"""

import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
fx = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_fixture.py")))
data = SimpleNamespace(**runpy.run_path(str(HERE / "library_template_data.py")))
require, sql, v1 = fx.require, fx.sql, fx.v1
TITLE = "My Library Template"
DESCRIPTION = "Template for creating 'My Library' for users"
OWNER, HANDOFF = "System", "handoff.txt"
ORIGINAL = "e07c30b2-3223-4267-b39c-bdf69e2affe3"
KEY = "default_repo_id"
VALID = {k: v for k, v in data.FILES.items() if not any(0xdc80 <= ord(c) <= 0xdcff for c in k)}
DIRECTORIES = sorted("/" + k for k, v in VALID.items() if v is None)
FILES = sorted("/" + k for k, v in VALID.items() if v is not None)


def order_of(items, present):
    if not present:
        require(items is None, "无模板场景出现输入目录")
        return []
    expected = {path.encode("utf-8", "surrogateescape").hex():
                hashlib.sha256(data).hexdigest() if data is not None else None
                for path, data in data.FILES.items()}
    require(items and len(items) == len(expected) and dict(items) == expected, "模板名称、类型或文件内容不符")
    order = []
    for key, _ in items:
        path = bytes.fromhex(key).decode("utf-8", "surrogateescape")
        if path in VALID:
            order.append(path)
    return order


def manifest(api, root, skip=()):
    storage = root / "seafile-data/storage"
    return {p.relative_to(storage).as_posix(): api.file_sha256(p)
            for p in storage.rglob("*") if p.is_file() and p.relative_to(storage).parts[1] not in skip}


class History(v1.History):
    def __init__(self, repo):
        super().__init__(repo)
        self.tree = {"": {}}

    def initial(self, stamp):
        obj = {"commit_id": "", "root_id": v1.ZERO, "repo_id": self.repo,
               "creator_name": OWNER, "creator": v1.ZERO, "description": "Created library",
               "ctime": stamp, "parent_id": None, "second_parent_id": None,
               "repo_name": TITLE, "repo_desc": DESCRIPTION, "repo_category": None,
               "no_local_history": 1, "version": 1}
        self.save(obj)

    def save(self, obj):
        obj["commit_id"] = v1.commit_id(json.dumps(obj).encode())
        self.store("commits", json.dumps(obj, ensure_ascii=False).encode())
        self.commits.append(obj)

    def append(self, path, stamps, ctime, window):
        parts = path.split("/")
        lower = max(window[0], self.commits[-1]["ctime"])
        for stamp in [*reversed(stamps), ctime]:
            lower = sql.in_window(stamp, [lower, window[1]])
        require(len(stamps) == len(parts), "缺少目录项时间")
        content = b"" if path == HANDOFF else VALID[path]
        oid = v1.ZERO
        if content is None:
            self.tree[path] = {}
        elif content:
            self.store("blocks", content)
            oid = self.store("fs", v1.fs_bytes(v1.file_object(content)))
        for i in reversed(range(len(parts))):
            name = parts[i]
            children = self.tree["/".join(parts[:i])]
            entry = {"id": oid, "mode": 0o40000, "mtime": stamps[i], "name": name}
            if i == len(parts) - 1 and content is not None:
                entry.update(mode=0o100644, size=len(content), modifier=OWNER)
                self.entries.append(entry)
            children[name] = entry
            oid = self.directory([children[key] for key in sorted(children, reverse=True)])
        action = "Added directory" if content is None else "Added"
        self.save({**self.commits[-1], "root_id": oid, "description": f'{action} "{parts[-1]}"',
                   "ctime": ctime, "parent_id": self.head})

    def recover(self, root, head, paths, window):
        # 只从实际对象借用秒值。实际分支、事件或文件名都不能决定预期提交顺序。
        chain = []
        for _ in paths:
            obj = fx.commit(root, self.repo, head)
            chain.append(obj)
            head = obj["parent_id"]
        if not self.commits:
            initial = fx.commit(root, self.repo, head)
            self.initial(sql.in_window(initial["ctime"], window))
        require(head == self.head, "父链没有接续建库或交接前的提交")
        for path, obj in zip(paths, reversed(chain), strict=True):
            oid, stamps = obj["root_id"], []
            for part in path.split("/"):
                children = json.loads(fx.object_data(root, self.repo, "fs", oid))["dirents"]
                matches = [item for item in children if item["name"] == part]
                require(len(matches) == 1, f"遍历顺序或目录项不符，缺少 {path}")
                stamps.append(matches[0]["mtime"])
                oid = matches[0]["id"]
            self.append(path, stamps, obj["ctime"], window)
            require(self.commits[-1] == obj, f"{path} 提交、目录或父链不符")

    def publish(self, rows, counters, *, mapped):
        rid, stamp = self.repo, self.commits[-1]["ctime"]
        require(all(row[1] != rid for row in rows["Repo"]), "新库复用了已有 UUID")
        for table, fields in {
            "Repo": [], "RepoOwner": [OWNER], "RepoHead": ["master"], "Branch": ["master", self.head],
            "RepoInfo": [TITLE, stamp, 1, 0, OWNER.lower(), 0, None],
        }.items():
            sql.insert(rows, counters, table, rid, *fields)
        if mapped:
            sql.remove(rows, "SystemInfo", {KEY})
            sql.insert(rows, counters, "SystemInfo", KEY, rid)
        self.stats(rows, counters)

    def stats(self, rows, counters):
        sql.target(rows, "Branch", self.repo)[3] = self.head
        sql.target(rows, "RepoInfo", self.repo)[3] = self.commits[-1]["ctime"]
        if not self.entries:
            return
        for table, fields in {"RepoSize": [self.size, self.head], "RepoFileCount": [len(self.entries)]}.items():
            if any(row[1] == self.repo for row in rows[table]):
                sql.target(rows, table, self.repo)[2:] = fields
            else:
                sql.insert(rows, counters, table, self.repo, *fields)
