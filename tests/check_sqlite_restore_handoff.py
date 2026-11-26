#!/usr/bin/env python3
"""Verify a queued virtual restore across core restart, fileserver startup and C handoff."""

import argparse
from contextlib import closing
import os
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import time

from compare_fileserver import FIXTURE_JWT, configure, reserve_port, running_fileserver
from compare_permissions import call_raw, read_json
from compare_share_writes import check, server, substitute
from compare_stage4 import seed_databases
from sqlite_v8 import load_fixtures, prepare_copy


def wait_for(label, read, expected):
    deadline = time.monotonic() + 8
    observed = read()
    while observed != expected and time.monotonic() < deadline:
        time.sleep(0.05)
        observed = read()
    check(label, expected, observed)


def observe(root, profile, c_core, go_core, go_fileserver):
    symbols = profile["symbols"]
    steps = {step["name"]: step for step in profile["steps"]}
    origin, view = symbols["origin"], symbols["virtual"]
    files = {"/zero.bin": steps["origin-observes-virtual-recovery"]["await_ret"],
             "/archive (1)/child.txt": steps["origin-observes-whole-recovered-directory"]["await_ret"]}
    flags = ("--enable-management-rpcs",)
    env = {"ENABLE_GO_FILESERVER": "true", "ENABLE_NOTIFICATION_SERVER": "false"}
    port = reserve_port(set())
    configure(root, port, go=True, overrides={})
    db_path = root / "data/seafile.db"

    def verify_files(client, repo, prefix=""):
        for path, oid in files.items():
            check(path, {"ret": oid}, call_raw(client, ["seafile_get_file_id_by_path", repo, prefix + path]))

    with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
        def queue():
            return db.execute("SELECT repo_id, head_id FROM GoFileWriteQueue ORDER BY repo_id").fetchall()

        def head(repo):
            return db.execute("SELECT commit_id FROM Branch WHERE repo_id = ? AND name = 'master'",
                              (repo,)).fetchone()[0]

        def sizes():
            query = ("SELECT s.size, f.file_count FROM RepoSize s JOIN RepoFileCount f USING (repo_id) "
                     "JOIN Branch b USING (repo_id) WHERE s.repo_id = ? AND b.name = 'master' "
                     "AND s.head_id = b.commit_id")
            return {name: [list(row) for row in db.execute(query, (symbols[name],))]
                    for name in ("origin", "virtual")}

        with server(go_core, root, env_overrides=env, extra_args=flags, require_running=True) as (client, _):
            before = head(origin)
            for step_name in ("restore-empty-file-on-virtual-path", "old-directory-is-restored-on-virtual-path"):
                request = substitute(steps[step_name]["rpc"], symbols)
                check(step_name, {"ret": 0}, call_raw(client, request))
            job = [(view, head(view))]
            check("提交后的持久队列", job, queue())
            check("文件服务启动前的原库 head", before, head(origin))
            verify_files(client, view)

        with server(go_core, root, env_overrides=env, extra_args=flags, require_running=True) as (client, endpoint):
            check("核心进程重启后的队列", job, queue())
            http_env = {**os.environ, **env, "JWT_PRIVATE_KEY": FIXTURE_JWT}
            with running_fileserver(go_fileserver, root, endpoint.parent, port, http_env, require_running=True):
                wait_for("文件服务接手后的队列", queue, [])
                wait_for("原库与虚拟库统计", sizes, profile["stored_stats"])
                verify_files(client, origin, "/work")
                verify_files(client, view)

        configure(root, port, go=False, overrides={})
        with server(c_core, root, env_overrides={**env, "ENABLE_GO_FILESERVER": "false"},
                    require_running=True) as (client, _):
            verify_files(client, origin, "/work")
            verify_files(client, view)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("c_core", type=Path)
    parser.add_argument("go_core", type=Path)
    parser.add_argument("go_fileserver", type=Path)
    args = parser.parse_args()
    fixtures = args.fixtures.resolve(strict=True)
    v2 = load_fixtures(fixtures)
    profile = read_json(fixtures / "file-restore-virtual.json")["profiles"]["virtual"]
    with TemporaryDirectory(prefix="sf-restore-", dir="/tmp") as directory:
        root = Path(directory) / "repository"
        prepare_copy(fixtures, v2, root, profile)
        seed_databases(root, substitute(profile["seed"], profile["symbols"]))
        observe(root, profile, args.c_core.resolve(strict=True), args.go_core.resolve(strict=True),
                args.go_fileserver.resolve(strict=True))
    print("虚拟库恢复队列重启后可消费，原库与虚拟库统计一致，C 接管可读")


if __name__ == "__main__":
    main()
