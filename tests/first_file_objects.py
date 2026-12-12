"""普通 v1 库的确定性输入和预期对象。时间取自实测，独立推导路径上的所有 ID。"""

import hashlib
import json
from pathlib import Path
import runpy
from uuid import UUID
import zlib

commit_id = runpy.run_path(str(Path(__file__).with_name("verify_fixtures.py")))["commit_id"]
ZERO = "0" * 40
OWNER = "owner@example.test"
NAME = "first-file"
DESCRIPTION = "v1"
INPUT = "/tmp/first-file-input"
FILES = (
    ("z-已有.txt", b"existing file\n"),
    ("首次 写入.txt", bytes(range(256)) + "合成内容\n".encode()),
    ("a-C.txt", b"C after takeover\n"),
)


def require(condition, message):
    if not condition:
        raise ValueError(message)


def sha1(data):
    return hashlib.sha1(data).hexdigest()


def fs_bytes(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()


def file_object(content):
    return {"block_ids": [sha1(content)], "size": len(content), "type": 1, "version": 1}


class History:
    """按建库、建目录、初始文件、首次写入和接管续写的顺序，保留每个版本。"""

    def __init__(self, repo):
        require(str(UUID(repo)) == repo and UUID(repo).version == 4, "造数库 ID 无效")
        self.repo = repo
        self.commits = []
        self.entries = []
        self.objects = {}

    @property
    def head(self):
        return self.commits[-1]["commit_id"]

    @property
    def size(self):
        return sum(entry["size"] for entry in self.entries)

    def store(self, kind, data):
        oid = commit_id(data) if kind == "commits" else sha1(data)
        self.objects[f"{kind}/{self.repo}/{oid[:2]}/{oid[2:]}"] = data
        return oid

    def append(self, window, ctime, directory_time=None, file_time=None):
        # 三个 time(NULL) 可跨秒。均应落在同一个原客户端请求的起止时间内。
        n = len(self.commits)
        times = [ctime]
        if n:
            times.insert(0, directory_time)
        if n >= 2:
            times.insert(0, file_time)
        require(all(type(t) is int and window[0] <= t <= window[1] for t in times)
                and times == sorted(times), "提交或目录项时间不在本次写入窗口内")
        root, desc = ZERO, "Created library"
        if n >= 2:
            name, content = FILES[n - 2]
            self.store("blocks", content)
            oid = self.store("fs", fs_bytes(file_object(content)))
            self.entries.append({"id": oid, "mode": 0o100644, "modifier": OWNER, "mtime": file_time,
                                 "name": name, "size": len(content)})
            self.entries.sort(key=lambda ent: ent["name"], reverse=True)
            desc = f'Added "{name}"'
        if n:
            if n == 1:
                desc = 'Added directory "docs"'
            docs = ZERO if not self.entries else self.directory(self.entries)
            self.docs = {"id": docs, "mode": 0o40000, "mtime": directory_time, "name": "docs"}
            root = self.directory([self.docs])
        commit = {
            "commit_id": "", "root_id": root, "repo_id": self.repo,
            "creator_name": OWNER, "creator": ZERO, "description": desc,
            "ctime": ctime, "parent_id": self.head if n else None, "second_parent_id": None,
            "repo_name": NAME, "repo_desc": DESCRIPTION, "repo_category": None,
            "no_local_history": 1, "version": 1,
        }
        commit["commit_id"] = commit_id(json.dumps(commit).encode())
        self.store("commits", json.dumps(commit, ensure_ascii=False).encode())
        self.commits.append(commit)

    def directory(self, entries):
        return self.store("fs", fs_bytes({"dirents": entries, "type": 3, "version": 1}))

    def verify(self, root, template=None):
        """停服后只读导出。检查完整父链、FS 原始字节和块内容，禁止漏写和额外对象。"""
        storage = root / "seafile-data/storage"
        seen, other = set(), {}
        for path in storage.rglob("*"):
            if not path.is_file():
                continue
            key = path.relative_to(storage).as_posix()
            kind, repo, prefix, tail = key.split("/")
            data = path.read_bytes()
            if repo != self.repo:
                other[key] = hashlib.sha256(data).hexdigest()
                continue
            require(key in self.objects, "出现未预期的存储对象")
            if kind == "fs":
                decoder = zlib.decompressobj()
                data = decoder.decompress(data)
                require(decoder.eof and not decoder.unused_data, "FS 压缩流不完整或含尾部数据")
            oid = commit_id(data) if kind == "commits" else sha1(data)
            require(prefix + tail == oid, f"{kind} 对象 ID 复算失败")
            # 父 ID 不参与提交散列。逐字核对完整提交能同时检查父链、原始描述和库元数据。
            require(data == self.objects[key], f"{kind} 对象字节或父链不符")
            seen.add(key)
        require(seen == self.objects.keys(), "缺少历史或当前可达对象")
        require(other and (template is None or template == other), "系统模板或其它库对象发生变化")
        return other
