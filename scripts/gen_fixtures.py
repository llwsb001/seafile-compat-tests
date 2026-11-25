#!/usr/bin/env python3
"""在 C baseline 上造 fixtures/v1。

做三件事：
1. 起一个干净的 sqlite baseline（conf / ccnet / seafile-data）
2. 通过 RPC 造覆盖性数据（普通库、加密库、virtual repo、只读分享、大文件、中文与超长路径、改名历史、回收站）
3. 导出 storage + db，并当场复算对象 ID：fs 对象（JSON 哈希）、commit（字段拼串哈希）、block（内容哈希）

用法：
  source scripts/env.sh
  python3 scripts/gen_fixtures.py

环境变量：
  SEAFILE_PREFIX  ~/opt/seafile-baseline
  SEAFILE_SRC     ~/seafile-src/seafile-server
  FIXTURE_OUT     ~/seafile-fixtures/v1
"""
import hashlib
import json
import os
import shutil
import zlib
import sqlite3
import struct
import subprocess
import sys
import tarfile
import time

PREFIX = os.environ.get("SEAFILE_PREFIX", os.path.expanduser("~/opt/seafile-baseline"))
SRC = os.environ.get("SEAFILE_SRC", os.path.expanduser("~/seafile-src/seafile-server"))
OUT = os.environ.get("FIXTURE_OUT", os.path.expanduser("~/seafile-fixtures/v1"))
WORK = os.environ.get("FIXTURE_WORK", os.path.expanduser("~/seafile-fixtures/runtime"))

sys.path.insert(0, os.path.join(SRC, "python"))
sys.path.insert(0, os.path.join(PREFIX, "lib", "python3.12", "site-packages"))

USER = "fixture@local"
USER2 = "reader@local"
PASSWORD = "fixture-pass"
ADMIN = "admin@local"

LOG = lambda m: print("[fixtures] " + m, flush=True)


def sh(cmd, **kw):
    return subprocess.run(cmd, shell=isinstance(cmd, str), check=True,
                          capture_output=True, text=True, **kw)


def setup_dirs():
    # 清掉上一轮遗留的 seaf-server，否则它会持续往 logs/ 写文件导致删不掉目录
    subprocess.run("pkill -f 'seaf-server -F ' >/dev/null 2>&1", shell=True)
    time.sleep(1)
    for _ in range(3):
        shutil.rmtree(WORK, ignore_errors=True)
        if not os.path.exists(WORK):
            break
        time.sleep(1)
    for d in ["conf", "ccnet/misc", "ccnet/GroupMgr", "ccnet/OrgMgr", "ccnet/PeerMgr",
              "seafile-data", "logs"]:
        os.makedirs(os.path.join(WORK, d), exist_ok=True)


def init_db():
    sql_dir = os.path.join(SRC, "scripts", "sql", "sqlite")
    pairs = [
        ("config", os.path.join(WORK, "ccnet/misc/config.db")),
        ("groupmgr", os.path.join(WORK, "ccnet/GroupMgr/groupmgr.db")),
        ("org", os.path.join(WORK, "ccnet/OrgMgr/orgmgr.db")),
        ("user", os.path.join(WORK, "ccnet/PeerMgr/usermgr.db")),
        ("seafile", os.path.join(WORK, "seafile-data/seafile.db")),
    ]
    for name, path in pairs:
        sh(f"sqlite3 {path} < {os.path.join(sql_dir, name + '.sql')}")


def write_conf():
    with open(os.path.join(WORK, "conf", "seafile.conf"), "w") as f:
        f.write("[fileserver]\nport=8099\n\n[database]\ntype = sqlite\n")


def start_server():
    env = dict(os.environ)
    env["LD_LIBRARY_PATH"] = os.path.join(PREFIX, "lib") + ":" + env.get("LD_LIBRARY_PATH", "")
    # seaf-server 强制要求 JWT_PRIVATE_KEY（仅用于签发 access token），与 ci/run.py 保持一致
    env.setdefault("JWT_PRIVATE_KEY", "@%ukmcl$k=9u-grs4azdljk(sn0kd!=mzc17xd7x8#!u$1x@kl")
    env.setdefault("SITE_ROOT", "http://127.0.0.1:8099")
    log = open(os.path.join(WORK, "logs", "seafile.log"), "w")
    proc = subprocess.Popen(
        [os.path.join(PREFIX, "bin", "seaf-server"),
         "-F", os.path.join(WORK, "conf"),
         "-c", os.path.join(WORK, "ccnet"),
         "-d", os.path.join(WORK, "seafile-data"),
         "-l", os.path.join(WORK, "logs", "seafile.log")],
        env=env, stdout=log, stderr=subprocess.STDOUT)
    sock = os.path.join(WORK, "seafile-data", "seafile.sock")
    for _ in range(60):
        if os.path.exists(sock):
            time.sleep(0.5)
            return proc
        if proc.poll() is not None:
            raise RuntimeError("seaf-server 启动失败，见 " + os.path.join(WORK, "logs", "seafile.log"))
        time.sleep(1)
    raise RuntimeError("等 socket 超时")


def build_data(tmp):
    os.environ["SEAFILE_DATA_DIR"] = os.path.join(WORK, "seafile-data")
    os.environ["SEAFILE_CENTRAL_CONF_DIR"] = os.path.join(WORK, "conf")
    os.environ["CCNET_CONF_DIR"] = os.path.join(WORK, "ccnet")
    from seaserv import ccnet_api, seafile_api

    for u, p in [(USER, PASSWORD), (USER2, PASSWORD), (ADMIN, PASSWORD)]:
        ccnet_api.add_emailuser(u, p, is_staff=(u == ADMIN), is_active=True)

    repos = {}

    # 1) 普通库：多层目录、空目录、小文件、中文与超长路径
    r1 = seafile_api.create_repo("plain-repo", "普通库", USER)
    repos["plain"] = r1
    seafile_api.post_dir(r1, "/", "docs", USER)
    seafile_api.post_dir(r1, "/docs", "sub", USER)
    seafile_api.post_dir(r1, "/docs", "empty-dir", USER)
    seafile_api.post_empty_file(r1, "/docs/sub", "empty.txt", USER)

    small = os.path.join(tmp, "small.txt")
    with open(small, "w") as f:
        f.write("hello seafile fixture\n" * 10)
    seafile_api.post_file(r1, small, "/docs/sub", "small.txt", USER)

    cn = os.path.join(tmp, "cn.txt")
    with open(cn, "w") as f:
        f.write("中文内容测试\n")
    seafile_api.post_file(r1, cn, "/", "中文报告 2026.txt", USER)

    # 超长路径：8 层，每层 40 字符
    parent = "/"
    for i in range(8):
        name = ("level-%d-" % i) + "x" * 34
        seafile_api.post_dir(r1, parent, name, USER)
        parent = parent.rstrip("/") + "/" + name
    long_name = "deep.txt"
    seafile_api.post_file(r1, small, parent, long_name, USER)

    # 2) 大文件：40MB，触发多块
    big = os.path.join(tmp, "big.bin")
    with open(big, "wb") as f:
        for _ in range(40):
            f.write(os.urandom(1024 * 1024))
    seafile_api.post_file(r1, big, "/docs", "big-40mb.bin", USER)

    # 3) 改名与移动，产生历史 commit
    seafile_api.rename_file(r1, "/docs/sub", "small.txt", "small-renamed.txt", USER)
    seafile_api.post_dir(r1, "/", "archive", USER)
    # 多文件接口：文件名需传 JSON 数组（服务端统一走 json 解析）
    seafile_api.move_file(r1, "/docs/sub", json.dumps(["small-renamed.txt"]),
                          r1, "/archive", json.dumps(["small-renamed.txt"]),
                          "1", USER, "0")

    # 4) 回收站：删除一个文件
    seafile_api.del_file(r1, "/docs", json.dumps(["big-40mb.bin"]), USER)
    seafile_api.post_file(r1, big, "/docs", "big-40mb.bin", USER)  # 再传一份，留下删除记录

    # 5) 只读分享给第二个用户
    seafile_api.share_subdir_to_user(r1, "/docs", USER, USER2, "r", "")

    # 6) 加密库
    r2 = seafile_api.create_repo("enc-repo", "加密库", USER, passwd="123", enc_version=2)
    repos["encrypted"] = r2
    seafile_api.set_passwd(r2, USER, "123")  # 加密库写操作前必须先在会话里设置口令
    seafile_api.post_dir(r2, "/", "secret", USER)
    enc = os.path.join(tmp, "secret.txt")
    with open(enc, "w") as f:
        f.write("encrypted fixture content\n")
    seafile_api.post_file(r2, enc, "/secret", "secret.txt", USER)

    # 7) virtual repo：从普通库的子目录派生
    vr = seafile_api.create_virtual_repo(r1, "/docs", "virtual-docs", "虚拟库", USER, "")
    repos["virtual"] = vr

    return repos


def sha1_file(path):
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_object(path):
    """返回 (解压后的字节, 是否压缩存储)。seafile 的 fs/commit 对象可能是 zlib 流。"""
    with open(path, "rb") as f:
        raw = f.read()
    if raw[:1] == b"\x78":
        return zlib.decompress(raw), True
    return raw, False


def fs_id_of(path, sep):
    raw, _ = read_object(path)
    obj = json.loads(raw.decode("utf-8"))
    data = json.dumps(obj, sort_keys=True, separators=sep, ensure_ascii=False).encode("utf-8")
    return hashlib.sha1(data).hexdigest()


def commit_id_of(path):
    """复刻 common/commit-mgr.c:compute_commit_id。

    SHA1( root_id[41] || creator_id[41] ||
          (creator_name+"\0" 若非空指针) || desc+"\0" || hton64(ctime) )
    注意 creator_id 固定按 41 字节喂入（40 位十六进制 + 结尾 \0）。
    """
    raw, _ = read_object(path)
    c = json.loads(raw.decode("utf-8"))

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


def export(repos):
    storage = os.path.join(WORK, "seafile-data", "storage")
    if os.path.exists(OUT):
        shutil.rmtree(OUT)
    for d in ["db/ccnet", "expected"]:
        os.makedirs(os.path.join(OUT, d), exist_ok=True)

    shutil.copy(os.path.join(WORK, "seafile-data", "seafile.db"), os.path.join(OUT, "db", "seafile.db"))
    for p in ["misc/config.db", "GroupMgr/groupmgr.db", "OrgMgr/orgmgr.db", "PeerMgr/usermgr.db"]:
        src = os.path.join(WORK, "ccnet", p)
        if os.path.exists(src):
            shutil.copy(src, os.path.join(OUT, "db", "ccnet", os.path.basename(p)))

    tar_path = os.path.join(OUT, "storage.tar")
    with tarfile.open(tar_path, "w") as t:
        t.add(storage, arcname="storage")

    db = sqlite3.connect(os.path.join(OUT, "db", "seafile.db"))
    rows = db.execute(
        "SELECT i.repo_id, i.name, COALESCE(o.owner_id, ''), i.is_encrypted, "
        "COALESCE(i.type, ''), COALESCE(b.commit_id, ''), "
        "COALESCE(v.origin_repo, ''), COALESCE(v.path, '') "
        "FROM RepoInfo i LEFT JOIN RepoOwner o ON i.repo_id = o.repo_id "
        "LEFT JOIN Branch b ON i.repo_id = b.repo_id AND b.name = 'master' "
        "LEFT JOIN VirtualRepo v ON i.repo_id = v.repo_id "
        "ORDER BY i.name").fetchall()
    db.close()
    with open(os.path.join(OUT, "repos.json"), "w") as f:
        json.dump([{"repo_id": r[0], "name": r[1], "owner": r[2],
                    "encrypted": int(r[3] or 0), "type": r[4], "head_commit_id": r[5],
                    "origin_repo_id": r[6], "origin_path": r[7]}
                   for r in rows], f, ensure_ascii=False, indent=2)

    objects = []
    fs_sep_match = {"spaces": 0, "compact": 0}
    fs_mismatch = []
    commit_ok = commit_bad = 0
    block_ok = block_bad = 0

    def object_id(path, fn):
        """seafile 对象存盘路径是 <2位hex>/<后38位hex>，id 需拼上父目录名。"""
        parent = os.path.basename(os.path.dirname(path))
        return (parent if len(parent) == 2 else "") + fn

    for root, _, files in os.walk(storage):
        for fn in files:
            path = os.path.join(root, fn)
            rel = os.path.relpath(path, storage).split(os.sep)
            kind = rel[0]
            repo_id = rel[1] if kind != "blocks" and len(rel) > 1 else ""
            oid = object_id(path, fn)
            raw, compressed = read_object(path)
            data = raw
            rec = {"type": kind, "repo_id": repo_id, "id": oid,
                   "stored_bytes": os.path.getsize(path), "content_bytes": len(data),
                   "compressed": compressed, "sha256_content": hashlib.sha256(data).hexdigest()}
            objects.append(rec)

            if kind == "fs":
                spaces = fs_id_of(path, (", ", ": "))
                compact = fs_id_of(path, (",", ":"))
                if spaces == oid:
                    fs_sep_match["spaces"] += 1
                elif compact == oid:
                    fs_sep_match["compact"] += 1
                else:
                    fs_mismatch.append(oid)
            elif kind == "commits":
                if commit_id_of(path) == oid:
                    commit_ok += 1
                else:
                    commit_bad += 1
            elif kind == "blocks":
                if hashlib.sha1(data).hexdigest() == oid:
                    block_ok += 1
                else:
                    block_bad += 1

    with open(os.path.join(OUT, "expected", "objects.jsonl"), "w") as f:
        for o in objects:
            f.write(json.dumps(o, ensure_ascii=False) + "\n")

    shutil.copyfile(tar_path, os.path.join(OUT, "storage.tar"))
    with open(os.path.join(OUT, "storage.tar"), "rb") as f:
        tar_sha = hashlib.sha256(f.read()).hexdigest()
    with open(os.path.join(OUT, "storage.tar.sha256"), "w") as f:
        f.write(tar_sha + "\n")

    with open(os.path.join(OUT, "db", "seafile.db"), "rb") as f:
        db_sha = hashlib.sha256(f.read()).hexdigest()

    manifest = {
        "fixture": "v1",
        "seafile_db_sha256": db_sha,
        "storage_tar_sha256": tar_sha,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "repos": repos,
        "counts": {
            "commits": sum(1 for o in objects if o["type"] == "commits"),
            "fs": sum(1 for o in objects if o["type"] == "fs"),
            "blocks": sum(1 for o in objects if o["type"] == "blocks"),
            "total_bytes": sum(o["content_bytes"] for o in objects),
        },
        "verify": {
            "fs_id_matches": fs_sep_match,
            "fs_mismatch": len(fs_mismatch),
            "commit_id_ok": commit_ok,
            "commit_id_bad": commit_bad,
            "block_sha1_ok": block_ok,
            "block_sha1_bad": block_bad,
        },
        "notes": [
            "块未匹配 sha1 的只可能是加密库的密文块",
            "冲突 commit 未覆盖：需要客户端合并产生，v2 再做",
        ],
    }
    with open(os.path.join(OUT, "manifest.json"), "w") as f:
        json.dump(manifest, f, ensure_ascii=False, indent=2)
    return manifest


def sha256_of(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def main():
    setup_dirs()
    init_db()
    write_conf()
    proc = start_server()
    tmp = os.path.join(WORK, "tmpfiles")
    os.makedirs(tmp, exist_ok=True)
    try:
        repos = build_data(tmp)
        LOG("数据造完：%s" % json.dumps(repos))
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    manifest = export(repos)
    LOG(json.dumps(manifest, ensure_ascii=False, indent=2))
    print("产出目录:", OUT)


if __name__ == "__main__":
    main()
