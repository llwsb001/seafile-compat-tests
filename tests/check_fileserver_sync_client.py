#!/usr/bin/env python3
"""Clone and fetch an incremental change with the pinned Seafile client."""

import argparse
from contextlib import closing, contextmanager
from hashlib import sha256 as digest
import json
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import time

from pysearpc import NamedPipeClient
from compare_fileserver import FIXTURE_JWT_KEY, configure, running_fileserver
from compare_permissions import call_raw, load_scenarios, prepare, read_json, sha256
from compare_share_writes import check, server
from compare_stage4 import restore_archive
from gen_encryption_snapshot import PASSWORD


PORT = 8082  # The client tries this port when direct HTTP sync is used.


def expect(client, method, *parameters):
    result = call_raw(client, [method, *parameters])
    if "ret" not in result:
        raise ValueError(f"{method} 失败，错误代码 {result.get('err_code')}")
    return result["ret"]


def head(root, repo):
    with closing(sqlite3.connect(root / "data/seafile.db")) as db:
        return db.execute("SELECT commit_id FROM Branch WHERE repo_id=? AND name='master'", (repo,)).fetchone()[0]


@contextmanager
def running_client(binary, root):
    config, data, checkout = (root / name for name in ("config", "data", "checkout"))
    for path in (config / "logs", data, checkout):
        path.mkdir(parents=True, exist_ok=True)
    sock = data / "seafile.sock"
    if sock.is_socket():
        sock.rename(data / f"stopped-{time.monotonic_ns()}.sock")
    log = config / "logs/seafile.log"
    with subprocess.Popen([str(binary), "-c", str(config), "-d", str(data), "-w", str(checkout)]) as proc:
        try:
            await_condition(sock.is_socket, proc)
            yield NamedPipeClient(str(sock), "seafile-rpcserver"), checkout
        except (OSError, ValueError) as error:
            log_text = log.read_text()[-4000:] if log.exists() else ""
            raise ValueError(f"客户端运行失败：{error}\n{log_text}") from error
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def await_condition(condition, process=None):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and (process is None or process.poll() is None):
        if condition():
            return
        time.sleep(0.1)
    raise ValueError("客户端未在时限内完成操作")


@contextmanager
def go_server(core, http, root):
    configure(root, PORT, go=True, overrides={})
    env = {"ENABLE_GO_FILESERVER": "true", "ENABLE_NOTIFICATION_SERVER": "false"}
    with server(core, root, env_overrides=env, extra_args=("--enable-management-rpcs",)) as (rpc, socket):
        with running_fileserver(http, root, socket.parent, PORT, {
            **os.environ, "JWT_PRIVATE_KEY": FIXTURE_JWT_KEY.decode("ascii"), **env,
        }):
            yield rpc


def run(c, core, http, client, fixtures):
    profile = read_json(fixtures / "sync-read.json")["profiles"]["encrypted-objects"]
    symbols = profile["symbols"]
    repo, owner, oid = symbols["enc"], symbols["owner"], symbols["enc_head"]
    v2 = fixtures.parent / "v2"
    scenario, _ = load_scenarios(v2, "permissions")
    with TemporaryDirectory(prefix="sf-client-", dir="/tmp") as tmp:
        workspace = Path(tmp)
        root, client_root = workspace / "server", workspace / "client"
        prepare(v2, scenario, root)
        restore_archive(fixtures.parent, root, profile["archive"])
        commit = read_json(root / "data/storage/commits" / repo / oid[:2] / oid[2:])
        original = "SQLite encrypted fixture v2\n密文恢复校验\n".encode()
        second = b"incremental download on the same client\n"
        with go_server(core, http, root) as rpc, running_client(client, client_root) as (desktop, checkout):
            token = expect(rpc, "seafile_generate_repo_token", repo, owner)
            worktree = checkout / "library"
            worktree.mkdir()

            result = expect(desktop, "seafile_clone", repo, 1, commit["repo_name"], str(worktree), token,
                            PASSWORD, commit["magic"], owner, commit["key"], commit["enc_version"],
                            json.dumps({"server_url": f"http://127.0.0.1:{PORT}", "is_readonly": 1}))
            check("克隆任务 ID", repo, result)
            await_condition(lambda: (worktree / "sealed.txt").exists())
            check("初次克隆明文摘要", digest(original).hexdigest(), sha256(worktree / "sealed.txt"))
            print("锁定客户端通过 Go fileserver 完成加密库克隆", flush=True)

        source = workspace / "added.txt"
        source.write_bytes(second)
        with server(c, root, env_overrides={"ENABLE_GO_FILESERVER": "true", "ENABLE_NOTIFICATION_SERVER": "false"}) as (rpc, _):
            check("C 解锁合成库", 0, expect(rpc, "seafile_set_passwd", repo, owner, PASSWORD))
            check("C 写入增量文件", 0, expect(rpc, "seafile_post_file", repo, str(source), "/", "added.txt", owner))
        if head(root, repo) == oid:
            raise ValueError("C 没有更新 head")

        with go_server(core, http, root), running_client(client, client_root):
            await_condition(lambda: (worktree / "added.txt").exists())
            check("增量下载明文摘要", digest(second).hexdigest(), sha256(worktree / "added.txt"))
            check("原文件明文摘要", digest(original).hexdigest(), sha256(worktree / "sealed.txt"))
            print("复用客户端数据完成增量下载，两个文件的明文摘要一致", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("c", "go-core", "go-fileserver", "client", "fixtures"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    try:
        run(*(path.resolve(strict=True) for path in (args.c, args.go_core, args.go_fileserver, args.client, args.fixtures)))
    except (KeyError, OSError, sqlite3.Error, ValueError) as error:
        parser.exit(1, f"桌面同步验收失败：{error}\n")


if __name__ == "__main__":
    main()
