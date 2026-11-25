#!/usr/bin/env python3
"""Write from two pinned clients and verify the Go data with C."""

import argparse
from contextlib import ExitStack
from hashlib import sha256 as digest
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.request import urlopen

from compare_fileserver import HOST, await_http, configure, reserve_port
from compare_permissions import load_scenarios, prepare
from compare_share_writes import check, server
from check_fileserver_sync_client import PORT, await_condition, expect, go_server, head, running_client


REPO = "2526f1ca-635b-4eb4-baf3-0db7fc20ff77"
OWNER = "owner@example.test"
FILES = {"left.txt": b"first device sync\n", "right.txt": b"second device sync\n"}


def run(c, core, http, daemon, fixtures):
    v2 = fixtures.parent / "v2"
    snapshot, _ = load_scenarios(v2, "permissions")
    with TemporaryDirectory(prefix="sf-two-", dir="/tmp") as directory:
        workspace = Path(directory)
        root = workspace / "server"
        prepare(v2, snapshot, root)
        old_head = head(root, REPO)
        clients = (workspace / "left", workspace / "right")
        checkouts = [instance / "checkout/library" for instance in clients]
        with go_server(core, http, root) as rpc:
            with ExitStack() as stack:
                desktops = [stack.enter_context(running_client(daemon, client))[0] for client in clients]
                for desktop, worktree in zip(desktops, checkouts, strict=True):
                    worktree.mkdir()
                    token = expect(rpc, "seafile_generate_repo_token", REPO, OWNER)
                    clone = expect(desktop, "seafile_clone", REPO, 1, "Private Sync", str(worktree), token,
                                   None, None, OWNER, None, 0,
                                   json.dumps({"server_url": f"http://{HOST}:{PORT}"}))
                    check("同步克隆任务", REPO, clone)
                await_condition(lambda: all(expect(desktop, "seafile_get_repo", REPO) for desktop in desktops))
            for worktree, (name, content) in zip(checkouts, FILES.items(), strict=True):
                (worktree / name).write_bytes(content)
            with ExitStack() as stack:
                for client in clients:
                    stack.enter_context(running_client(daemon, client))
                await_condition(lambda: all((worktree / name).is_file() and (worktree / name).read_bytes() == content
                                            for worktree in checkouts for name, content in FILES.items()))
            print("锁定的两个桌面客户端经 Go 写入并收敛", flush=True)

        new_head = head(root, REPO)
        if new_head == old_head:
            raise ValueError("两个客户端完成后主分支没有更新")
        port = reserve_port({PORT})
        configure(root, port, go=False, overrides={})
        with server(c, root, env_overrides={"ENABLE_GO_FILESERVER": "false"}) as (rpc, _):
            await_http(port)
            check("C 读取共享分支提交", new_head, expect(rpc, "seafile_get_commit", REPO, 1, new_head)["id"])
            for name, content in FILES.items():
                file_id = expect(rpc, "seafile_get_file_id_by_path", REPO, f"/{name}")
                token = expect(rpc, "seafile_web_get_access_token", REPO, file_id, "download", OWNER, 0)
                with urlopen(f"http://{HOST}:{port}/files/{token}/{name}", timeout=5) as response:
                    check(f"C 读取 {name} 的 SHA-256", digest(content).hexdigest(), digest(response.read()).hexdigest())
        print("C 接管后读取到两个客户端的原始字节", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("c", "go-core", "go-fileserver", "client", "fixtures"):
        parser.add_argument("--" + name, type=Path, required=True)
    args = parser.parse_args()
    try:
        run(*(path.resolve(strict=True) for path in (args.c, args.go_core, args.go_fileserver, args.client, args.fixtures)))
    except (KeyError, OSError, ValueError) as error:
        parser.exit(1, f"双客户端同步验收失败：{error}\n")


if __name__ == "__main__":
    main()
