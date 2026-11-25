#!/usr/bin/env python3
"""离线校验 fixtures/v1：只解包 storage.tar + 复算 id，不启动 seaf-server。

用途：给任何语言实现一个"照抄就对"的参照实现，也是 fixture 自身的回归测试。
退出码 0 = 全部一致。

用法：python3 tests/verify_fixtures.py fixtures/v1
"""
import hashlib
import json
import sqlite3
import struct
import sys
import tarfile
import tempfile
import zlib
from collections import Counter
from contextlib import closing
from pathlib import Path


def read_object(path: Path, kind: str) -> tuple[bytes, int]:
    raw = path.read_bytes()
    data = zlib.decompress(raw) if kind == "fs" else raw
    return data, len(raw)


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


def object_path(storage: Path, kind: str, repo_id: str, oid: str) -> Path:
    return storage / kind / repo_id / oid[:2] / oid[2:]


def load_json(storage: Path, kind: str, repo_id: str, oid: str):
    data, _ = read_object(object_path(storage, kind, repo_id, oid), kind)
    return json.loads(data)


def walk_fs(storage, repo_id, fid, prefix=""):
    """递归展开目录树，返回 [(path, size, kind)]。"""
    out = []
    if fid == "0" * 40:
        return out
    obj = load_json(storage, "fs", repo_id, fid)
    for ent in obj.get("dirents", []):
        name = ent["name"]
        path = prefix + "/" + name if prefix else name
        mode = int(ent["mode"], 8) if isinstance(ent["mode"], str) else int(ent["mode"])
        if mode & 0o040000:
            out.append((path, 0, "dir"))
            out.extend(walk_fs(storage, repo_id, ent["id"], path))
        else:
            out.append((path, ent.get("size", 0), "file"))
    return out


def extract_storage(fixtures_dir: Path, destination: str) -> None:
    expected_hash = (fixtures_dir / "storage.tar.sha256").read_text(encoding="ascii").strip()
    with (fixtures_dir / "storage.tar").open("rb") as archive:
        actual_hash = hashlib.file_digest(archive, "sha256").hexdigest()
        if actual_hash != expected_hash:
            raise ValueError(f"storage.tar SHA-256 不符，预期 {expected_hash}，实际 {actual_hash}")
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:") as tar:
            tar.extractall(destination, filter="data")


def verify_database(path: Path, expected_hash: str) -> None:
    with path.open("rb") as database:
        actual_hash = hashlib.file_digest(database, "sha256").hexdigest()
    if actual_hash != expected_hash:
        raise ValueError(f"seafile.db SHA-256 不符，预期 {expected_hash}，实际 {actual_hash}")


def main(fixtures_dir: Path) -> int:
    manifest = json.loads((fixtures_dir / "manifest.json").read_text(encoding="utf-8"))
    with (fixtures_dir / "expected" / "objects.jsonl").open(encoding="utf-8") as inventory:
        expected = [json.loads(line) for line in inventory]
    counts = {kind: manifest["counts"][kind] for kind in ("blocks", "fs", "commits")}
    if not expected or Counter(rec["type"] for rec in expected) != Counter(counts):
        raise ValueError(f"对象数量与 manifest.json 不符，预期 {counts}，清单有 {len(expected)} 项")

    with tempfile.TemporaryDirectory(prefix="verify-fx-") as tmp:
        extract_storage(fixtures_dir, tmp)
        storage = Path(tmp) / "storage"
        bad = []
        checked = dict.fromkeys(counts, 0)

        for rec in expected:
            kind = rec["type"]
            oid = rec["id"]
            repo_id = rec["repo_id"]
            if repo_id:
                path = object_path(storage, kind, repo_id, oid)
                paths = [path] if path.is_file() else []
            else:
                paths = sorted((storage / kind).glob(f"*/{oid[:2]}/{oid[2:]}"))
            if not paths:
                bad.append((kind, oid, "missing"))
                continue
            checked[kind] += 1
            if rec["compressed"] != (kind == "fs"):
                bad.append((kind, oid, "compressed flag mismatch"))
            for path in paths:
                data, stored_size = read_object(path, kind)
                if kind == "blocks":
                    got = hashlib.sha1(data).hexdigest()
                elif kind == "fs":
                    got = fs_id(data)
                else:
                    got = commit_id(data)
                if got != oid:
                    bad.append((kind, oid, got))
                if stored_size != rec["stored_bytes"] or len(data) != rec["content_bytes"]:
                    bad.append((kind, oid, "object size mismatch"))
                if hashlib.sha256(data).hexdigest() != rec["sha256_content"]:
                    bad.append((kind, oid, "content SHA-256 mismatch"))

        print("对象校验:", checked, "坏:", len(bad))
        for b in bad[:5]:
            print("  BAD", b)

        if bad:
            return 1

        db_path = fixtures_dir / "db" / "seafile.db"
        verify_database(db_path, manifest["seafile_db_sha256"])
        db_uri = db_path.resolve().as_uri()
        with closing(sqlite3.connect(f"{db_uri}?mode=ro", uri=True)) as db:
            repo = db.execute(
                "SELECT i.repo_id, i.name, b.commit_id FROM RepoInfo i "
                "JOIN Branch b ON i.repo_id=b.repo_id AND b.name='master' "
                "WHERE i.name='plain-repo'").fetchone()
        if repo is None:
            raise ValueError("seafile.db 中找不到 plain-repo 的 master head")
        repo_id, name, head = repo
        root = load_json(storage, "commits", repo_id, head)["root_id"]
        tree = walk_fs(storage, repo_id, root)
        files = sorted(x for x in tree if x[2] == "file")
        print("%s 树: %d 项，文件 %d" % (name, len(tree), len(files)))
        for fp, size, _ in files[:8]:
            print("   %-58s %d" % (fp, size))
        return 0


if __name__ == "__main__":
    try:
        sys.exit(main(Path(sys.argv[1] if len(sys.argv) > 1 else "fixtures/v1")))
    except (OSError, ValueError, sqlite3.Error, tarfile.TarError, zlib.error) as error:
        sys.exit(f"样本校验失败，{error}")
