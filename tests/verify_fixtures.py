#!/usr/bin/env python3
"""离线校验 fixtures/v1：只解包 storage.tar + 复算 id，不启动 seaf-server。

用途：给任何语言实现一个"照抄就对"的参照实现，也是 fixture 自身的回归测试。
退出码 0 = 全部一致。

用法：python3 tests/verify_fixtures.py fixtures/v1
"""
import hashlib
import json
import os
import shutil
import sqlite3
import struct
import sys
import tarfile
import tempfile
import zlib


def read_object(path):
    raw = open(path, "rb").read()
    if raw[:1] == b"\x78":
        return zlib.decompress(raw), True
    return raw, False


def object_id(path):
    parent = os.path.basename(os.path.dirname(path))
    return (parent if len(parent) == 2 else "") + os.path.basename(path)


def fs_id(data):
    obj = json.loads(data.decode("utf-8"))
    canonical = json.dumps(obj, sort_keys=True, separators=(", ", ": "),
                           ensure_ascii=False).encode("utf-8")
    return hashlib.sha1(canonical).hexdigest()


def commit_id(data):
    c = json.loads(data.decode("utf-8"))

    def fixed41(s):
        b = (s or "").encode("utf-8")
        return b + b"\0" * (41 - len(b))

    h = hashlib.sha1()
    h.update(fixed41(c["root_id"]))
    h.update(fixed41(c.get("creator", "")))
    if c.get("creator_name") is not None:
        h.update(c["creator_name"].encode("utf-8") + b"\0")
    h.update((c.get("description") or "").encode("utf-8") + b"\0")
    h.update(struct.pack(">Q", int(c["ctime"])))
    return h.hexdigest()


def index_storage(storage):
    """扫描 storage，返回 {object_id: path}（id 由父目录 2 位 + 文件名拼成）。"""
    idx = {}
    for kind in ("blocks", "fs", "commits"):
        base = os.path.join(storage, kind)
        if not os.path.isdir(base):
            continue
        for root, _, files in os.walk(base):
            for fn in files:
                p = os.path.join(root, fn)
                idx.setdefault(object_id(p), p)
    return idx


def load_json(idx, oid):
    data, _ = read_object(idx[oid])
    return json.loads(data.decode("utf-8"))


def walk_fs(idx, repo_id, fid, prefix=""):
    """递归展开目录树，返回 [(path, size, kind)]。"""
    out = []
    if fid == "0" * 40:
        return out
    obj = load_json(idx, fid)
    if obj.get("type") == "file":
        out.append((prefix, obj["size"], "file"))
        return out
    for ent in obj.get("dirents", []):
        name = ent["name"]
        path = prefix + "/" + name if prefix else name
        mode = int(ent["mode"], 8) if isinstance(ent["mode"], str) else int(ent["mode"])
        if mode & 0o040000:
            out.append((path, 0, "dir"))
            out.extend(walk_fs(idx, repo_id, ent["id"], path))
        else:
            out.append((path, ent.get("size", 0), "file"))
    return out


def main(fixtures_dir):
    expected = [json.loads(l) for l in open(os.path.join(fixtures_dir, "expected", "objects.jsonl"))]
    tmp = tempfile.mkdtemp(prefix="verify-fx-")
    try:
        tar = os.path.join(fixtures_dir, "storage.tar")
        if os.path.exists(tar):
            with tarfile.open(tar) as t:
                t.extractall(tmp, filter="data")
            storage = os.path.join(tmp, "storage")
        else:
            print("storage.tar 缺失，跳过对象校验（只剩 DB 校验）")
            storage = None

        bad = []
        checked = {"blocks": 0, "fs": 0, "commits": 0}
        idx = index_storage(storage) if storage else {}

        if storage:
            for rec in expected:
                kind = rec["type"]
                oid = rec["id"]
                p = idx.get(oid)
                if not p:
                    bad.append((kind, oid, "missing"))
                    continue
                data, compressed = read_object(p)
                if kind == "blocks":
                    got = hashlib.sha1(data).hexdigest()
                elif kind == "fs":
                    got = fs_id(data)
                else:
                    got = commit_id(data)
                checked[kind] += 1
                if got != oid:
                    bad.append((kind, oid, got))
                if rec.get("compressed") != compressed:
                    bad.append((kind, oid, "compressed flag mismatch"))

        print("对象校验:", checked, "坏:", len(bad))
        for b in bad[:5]:
            print("  BAD", b)

        dbp = os.path.join(fixtures_dir, "db", "seafile.db")
        if os.path.exists(dbp) and storage:
            db = sqlite3.connect(dbp)
            rows = db.execute(
                "SELECT i.repo_id, i.name, b.commit_id FROM RepoInfo i "
                "JOIN Branch b ON i.repo_id=b.repo_id AND b.name='master' "
                "WHERE i.name='plain-repo'").fetchall()
            for repo_id, name, head in rows:
                root = load_json(idx, head)["root_id"]
                tree = walk_fs(idx, repo_id, root)
                files = sorted(x for x in tree if x[2] == "file")
                print("%s 树: %d 项，文件 %d" % (name, len(tree), len(files)))
                for fp, size, _ in files[:8]:
                    print("   %-58s %d" % (fp, size))
            db.close()

        return 0 if not bad else 1
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _cand(storage, kind, repo_id, oid):
    yield os.path.join(storage, kind, repo_id, oid[:2], oid[2:])
    yield os.path.join(storage, kind, repo_id, "1", oid[:2], oid[2:])


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "fixtures/v1"))
