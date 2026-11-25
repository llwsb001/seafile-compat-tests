#!/usr/bin/env python3
"""Open synthetic fileserver objects written by Go with the locked C baseline."""

import argparse
from contextlib import closing
from hashlib import sha1
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import quote
from urllib.request import urlopen

from compare_fileserver import HOST, await_http, configure, reserve_port
from compare_permissions import call_raw, load_scenarios, prepare, read_json, sha256
from compare_share_writes import BASELINE_COMMIT, check, server


OWNER = "object-fixture@example.test"
FILENAME = "海边 & 检查.txt"
PLAINTEXT = b"x" * (8 << 20) + b"final block"
EMPTY_OBJECT = "0" * 40


def seed_repos(root: Path, heads: dict[str, str]) -> None:
    with closing(sqlite3.connect(root / "data/seafile.db")) as db, db:
        for repo, head in heads.items():
            db.execute("INSERT INTO Repo (repo_id) VALUES (?)", (repo,))
            db.execute("INSERT INTO RepoOwner (repo_id, owner_id) VALUES (?, ?)", (repo, OWNER))
            db.execute("INSERT INTO RepoHead (repo_id, branch_name) VALUES (?, 'master')", (repo,))
            db.execute("INSERT INTO Branch (repo_id, name, commit_id) VALUES (?, 'master', ?)", (repo, head))


def rpc_result(client, method: str, *args):
    response = call_raw(client, [method, *args])
    if "ret" not in response:
        raise ValueError(f"{method} 失败，错误代码 {response.get('err_code')}")
    return response["ret"]


def read_http(port: int, path: str) -> bytes:
    with urlopen(f"http://{HOST}:{port}{path}", timeout=5) as response:
        return response.read()


def read_repo(client, port: int, storage: Path, repo: str, head: str) -> bool:
    commit = read_json(storage / "commits" / repo / head[:2] / head[2:])
    parent = commit["parent_id"]
    encrypted = commit.get("encrypted") == "true"
    check("C 读取当前提交", head, rpc_result(client, "seafile_get_commit", repo, 1, head)["id"])
    check("C 读取父提交", parent, rpc_result(client, "seafile_get_commit", repo, 1, parent)["id"])
    entries = rpc_result(client, "seafile_list_dir_by_path", repo, head, "/")
    check("C 读取目录", sorted((FILENAME, "empty.txt")), sorted(entry["obj-name"] for entry in entries))
    file_id = rpc_result(client, "seafile_get_file_id_by_path", repo, f"/{FILENAME}")
    empty = rpc_result(client, "seafile_get_file_id_by_path", repo, "/empty.txt")
    check("空文件 ID", EMPTY_OBJECT, empty)
    blocks = rpc_result(client, "seafile_list_file_blocks", repo, file_id, 0, 100).splitlines()
    check("文件块数", 2, len(blocks))
    token = rpc_result(client, "seafile_web_get_access_token", repo, file_id, "downloadblks", OWNER, 0)
    plaintext = bytearray()
    for block in blocks:
        data = read_http(port, f"/blks/{token}/{block}")
        check("块 SHA-1", block, sha1(data).hexdigest())
        if encrypted:
            data = subprocess.run(
                ["openssl", "enc", "-d", "-aes-256-cbc", "-K", "22" * 32, "-iv", "33" * 16],
                input=data, check=True, stdout=subprocess.PIPE,
            ).stdout
        plaintext.extend(data)
    check("块拼接后的原始字节", True, plaintext == PLAINTEXT)
    if not encrypted:
        token = rpc_result(client, "seafile_web_get_access_token", repo, file_id, "download", OWNER, 0)
        check("C 下载完整文件", True, read_http(port, f"/files/{token}/{quote(FILENAME)}") == PLAINTEXT)
        token = rpc_result(client, "seafile_web_get_access_token", repo, empty, "download", OWNER, 0)
        check("C 下载空文件", True, read_http(port, f"/files/{token}/empty.txt") == b"")
    print(f"C 已读取 Go 写出的 {commit['repo_name']} 提交链、目录和文件块")
    return encrypted


def run(fixtures: Path, baseline: Path, object_test: Path) -> None:
    v2 = fixtures.parent / "v2"
    manifest = read_json(fixtures / "manifest.json")
    check("v7 C 基线", BASELINE_COMMIT, manifest["c_commit"])
    check("v2 清单摘要", manifest["v2_manifest_sha256"], sha256(v2 / "manifest.json"))
    snapshot, _ = load_scenarios(v2, "permissions")
    with TemporaryDirectory(prefix="sf-objects-", dir="/tmp") as directory:
        workspace = Path(directory)
        root = workspace / "c"
        objects = workspace / "objects"
        prepare(v2, snapshot, root)
        subprocess.run(
            [str(object_test), "-test.run=^TestSQLiteWriteFileObjects$"], check=True,
            env={**os.environ, "SEAFILE_TEST_OBJECT_EXPORT": str(objects)},
        )
        storage = root / "data/storage"
        shutil.copytree(objects / "storage", storage, dirs_exist_ok=True)
        heads = read_json(objects / "heads.json")
        check("Go 导出的合成库数", 2, len(heads))
        seed_repos(root, heads)
        port = reserve_port(set())
        configure(root, port, go=False, overrides={})
        with server(baseline, root, env_overrides={"ENABLE_GO_FILESERVER": "false"}) as (client, _):
            await_http(port)
            observed = sorted(read_repo(client, port, storage, repo, head) for repo, head in heads.items())
        check("普通及加密库", [False, True], observed)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("object_test", type=Path)
    args = parser.parse_args()
    try:
        run(args.fixtures.resolve(), args.baseline.resolve(strict=True), args.object_test.resolve(strict=True))
    except (KeyError, ValueError, OSError, sqlite3.Error, subprocess.CalledProcessError) as error:
        parser.exit(1, f"C 对象接管失败：{error}\n")


if __name__ == "__main__":
    main()
