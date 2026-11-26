#!/usr/bin/env python3
"""Let the locked C core read and write a copy after Go collects SQLite blocks."""

import argparse
from hashlib import sha1, sha256
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from compare_fileserver import configure, http_request, reserve_port
from compare_permissions import call_raw, read_json
from compare_share_writes import check, server
from sqlite_v8 import load_fixtures, prepare_copy


ORIGIN = "509d87ab-3656-4b95-923d-d9d5e3724a61"
VIEW = "21731d14-3618-4806-a14e-3a36d8dd6ae0"
TRASH = "8b147ee0-304b-4243-a641-cc68725cb7a4"
OWNER = "owner@example.test"
RETAINED = {
    "head-only-with-virtual-base": ("merge", "virtual-base", "virtual-head"),
    "finite-history-with-merge": ("merge", "left", "right", "virtual-base", "virtual-head"),
}


def verify_handoff(root, baseline, port, retained):
    with server(baseline, root, env_overrides={"ENABLE_GO_FILESERVER": "false"},
                require_running=True) as (client, _):
        check("C 恢复回收站库", {"ret": 0}, call_raw(client, ["restore_repo_from_trash", TRASH]))
        for repo, names in ((ORIGIN, retained), (TRASH, ("trash-head",))):
            token = call_raw(client, ["seafile_generate_repo_token", repo, OWNER])["ret"]
            for tag in names:
                data = (tag + " synthetic content\n").encode()
                block = sha1(data).hexdigest()
                response = http_request(port, {
                    "method": "GET", "path": f"/repo/{repo}/block/{block}",
                    "headers": {"Seafile-Repo-Token": token}, "response": "bytes",
                }, {})["http"]
                check(f"C 读取 {tag}", {"status": 200, "headers": {},
                      "body": {"size": len(data), "sha256": sha256(data).hexdigest()}}, response)
        for repo in (ORIGIN, VIEW, TRASH):
            repo_object = call_raw(client, ["seafile_get_repo", repo])["ret"]
            result = call_raw(client, ["seafile_list_dir_by_path", repo, repo_object["head-cmmt-id"], "/"])
            check(f"C 读取库 {repo} 的目录", True, bool(result["ret"]))
        check("C 接管后写入", {"ret": 0}, call_raw(
            client, ["seafile_post_empty_file", ORIGIN, "/", "handoff.txt", OWNER]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("go_gc", type=Path)
    args = parser.parse_args()
    fixtures = args.fixtures.resolve(strict=True)
    v2 = load_fixtures(fixtures)
    profiles = read_json(fixtures / "maintenance/gc-blocks.json")["profiles"]
    for name, retained in RETAINED.items():
        with TemporaryDirectory(prefix="gch-", dir="/tmp") as directory:
            root = Path(directory) / "copy"
            prepare_copy(fixtures, v2, root, profiles[name])
            data = root / "data"
            (data / "tmpfiles").mkdir(exist_ok=True)
            subprocess.run([str(args.go_gc.resolve(strict=True)), "-F", str(root), "-c", str(root / "ccnet"),
                            "-d", str(data), ORIGIN], check=True, timeout=45, env={**os.environ, "TZ": "UTC"})
            port = reserve_port(set())
            configure(root, port, go=False, overrides={})
            verify_handoff(root, args.baseline.resolve(strict=True), port, retained)
            print(f"{name}：C 接管后通过块读取、回收站恢复和继续写入")


if __name__ == "__main__":
    main()
