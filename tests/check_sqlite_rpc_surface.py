#!/usr/bin/env python3
"""Record the candidate Linux SQLite RPCs on retained C and installed Go."""

import argparse
from contextlib import closing
import json
from pathlib import Path
import re
import sqlite3
from tempfile import TemporaryDirectory
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from check_fileserver_seahub import HUB, OWNER, PASSWORD, login, resources, upload
from check_fileserver_sync_client import expect
from check_sqlite_release_load import digest, existing, init_instance, installed_release, runtime
from compare_permissions import call_raw
from compare_share_writes import BASELINE_COMMIT, check

OTHER = "surface-other@example.test"
MISSING = "b95bb53f-fe08-469f-b060-50cc4ca4bbd1"
EMPTY_OBJECT = "0" * 40


def shape(value):
    if isinstance(value, list):
        return [shape(item) for item in value]
    if isinstance(value, dict):
        sensitive = {"magic", "random_key", "random-key", "salt", "pwd_hash", "pwd-hash", "passwd", "password"}
        times = {"ctime", "mtime", "last-modified", "last-modify", "last_modify"}
        return {key: ({"fixture_string_length": len(item)} if key in sensitive and isinstance(item, str)
                      else shape(item)) for key, item in sorted(value.items()) if key not in times}
    if isinstance(value, str):
        if re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", value):
            return "<repo-id>"
        if re.fullmatch(r"[0-9a-f]{40}", value):
            return "<object-id>"
    return value


def branches_and_owner(root, repo):
    with closing(sqlite3.connect(root / "data/seafile.db")) as db:
        branch = db.execute("SELECT commit_id FROM Branch WHERE repo_id=? AND name='master'", (repo,)).fetchone()
        owner = db.execute("SELECT owner_id FROM RepoOwner WHERE repo_id=?", (repo,)).fetchone()
        return branch, owner


def consumer_response(path, token):
    req = Request(HUB + path, headers={"Authorization": "Token " + token})
    try:
        with urlopen(req, timeout=15) as response:
            return response.status
    except HTTPError as error:
        with error:
            return error.code


def exercise(root, rpc, workspace):
    for email, role in ((OWNER, 1), (OTHER, 0)):
        check("创建样本用户", 0, expect(rpc, "add_emailuser", email, PASSWORD, role, 1))
    repo, extra = (expect(rpc, "seafile_create_repo", name, "RPC surface", OWNER, None, 2, None, None)
                   for name in ("SQLite Surface", "SQLite Auxiliary"))
    auth = login()
    check("创建样本目录", 0, expect(rpc, "seafile_mkdir_with_parents", repo, "/", "Shared", OWNER))
    upload(repo, auth, "surface.txt", b"SQLite RPC surface fixture")
    file_id = expect(rpc, "seafile_get_file_id_by_path", repo, "/surface.txt")
    dir_id = expect(rpc, "seafile_get_dir_id_by_path", repo, "/")
    virtual = expect(rpc, "create_virtual_repo", repo, "/Shared", "surface view", "", OWNER, "")
    temporary = workspace / "source.txt"
    temporary.write_bytes(b"RPC import fixture")
    head = branches_and_owner(root, repo)[0][0]
    users = {
        "admin_libraries": "/api/v2.1/admin/libraries/?page=1&per_page=2",
        "directory": f"/api/v2.1/repos/{repo}/dir/?p=/",
        "search": f"/api/v2.1/search-file/?{urlencode({'repo_id': repo, 'q': 'surface'})}",
    }
    http = {name: consumer_response(path, auth) for name, path in users.items()}
    reads = {
        "seafile_get_repos_by_id_prefix": [repo[:8], 0, 2],
        "seafile_get_repo_list": [0, 2, "name", 1],
        "seafile_count_repos": [],
        "seafile_get_orphan_repo_list": [],
        "seafile_search_repos_by_name": ["SQLite Surface"],
        "seafile_server_repo_size": [repo],
        "seafile_repo_query_access_property": [repo],
        "seafile_is_valid_filename": [repo, "surface.txt"],
        "list_dir_with_perm": [repo, "/", dir_id, OWNER, 0, 2],
        "seafile_list_file_blocks": [repo, file_id, 0, 2],
        "seafile_get_file_size": [repo, 1, file_id],
        "seafile_get_dir_size": [repo, 1, dir_id],
        "seafile_calc_files_last_modified": [repo, "/", 2],
        "seafile_check_repo_blocks_missing": [repo, json.dumps([EMPTY_OBJECT])],
        "get_total_file_number": [],
        "get_total_storage": [],
        "search_files": [repo, "surface"],
        "search_files_by_path": [repo, "/", "surface"],
        "seafile_get_shared_users_for_subdir": [repo, "/Shared", OWNER],
        "seafile_get_shared_groups_for_subdir": [repo, "/Shared", OWNER],
        "seafile_branch_gets": [repo],
        "get_virtual_repos_by_owner": [OWNER],
        "get_virtual_repo": [repo, "/Shared", OWNER],
        "get_system_default_repo_id": [],
        "generate_magic_and_random_key": [2, MISSING, PASSWORD],
    }
    writes = {
        "seafile_set_repo_owner": [extra, OTHER],
        "seafile_edit_repo": [repo, "SQLite Surface Renamed", "updated", OWNER],
        "seafile_change_repo_passwd": [extra, PASSWORD, PASSWORD + "-new", OTHER],
        "seafile_upgrade_repo_pwd_hash_algorithm": [extra, OTHER, PASSWORD, "pbkdf2", "1000"],
        "seafile_repo_set_access_property": [repo, "own"],
        "seafile_post_file": [repo, str(temporary), "/", "post.txt", OWNER],
        "seafile_post_multi_files": [repo, "/", json.dumps(["multi.txt"]), json.dumps([str(temporary)]), OWNER, 0],
        "seafile_create_enc_repo": [MISSING, "Encrypted", "", OWNER, "0"*64, "0"*96, "", 2, None, None, None],
        "set_base_commit": [virtual, head],
        "set_repo_status": [repo, 1],
    }
    responses = {}
    for name, parameters in reads.items():
        responses[name] = {"response": shape(call_raw(rpc, [name, *parameters]))}
    for name, parameters in writes.items():
        target = parameters[0]
        before = branches_and_owner(root, target)
        response = call_raw(rpc, [name, *parameters])
        after = branches_and_owner(root, target)
        responses[name] = {"response": shape(response), "branch_changed": before[0] != after[0],
                           "owner_changed": before[1] != after[1]}
    check("35 个计划候选", 35, len(responses))
    failures = [line for log in workspace.glob("*seahub.log") for line in log.read_text(errors="replace").splitlines()
                if re.match(r"^[A-Za-z_.]*(?:Error|Exception): ", line)]
    return {"rpc": responses, "seahub_http": http, "seahub_exceptions": list(dict.fromkeys(failures))}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixtures", "baseline", "archive", "go-install", "seahub", "seahub-python"):
        parser.add_argument("--" + name, type=existing, required=True)
    parser.add_argument("--archive-sha256", required=True)
    parser.add_argument("--seahub-db", type=existing)
    parser.add_argument("--report", type=Path, required=True)
    args = parser.parse_args()
    args.notification = args.go_install / "seafile/bin/notification-server"
    report = {"c_source": BASELINE_COMMIT, "c_binary_sha256": digest(args.baseline),
              "go_candidate": installed_release(args), "observed": {}}
    for name in ("c", "go"):
        with TemporaryDirectory(prefix="sf-surface-", dir="/tmp") as directory:
            workspace = Path(directory)
            root = workspace / "server"
            init_instance(args, root, workspace)
            with resources(args, root, workspace), runtime(args, root, workspace, go=name == "go") as (rpc, _):
                report["observed"][name] = exercise(root, rpc, workspace)
    with args.report.open("x", encoding="utf-8") as output:
        json.dump(report, output, ensure_ascii=False, indent=2)
        output.write("\n")
    baseline = report["observed"]["c"]
    for name, observation in baseline["rpc"].items():
        response = observation["response"]
        check(f"锁定 C 注册 {name}", False, response.get("err_msg", "").startswith("cannot find function"))
        check(f"锁定 C 业务响应 {name}", True, "ret" in response or "err_code" in response)
    for name in ("admin_libraries", "directory"):
        check(f"锁定 Seahub {name}", 200, baseline["seahub_http"][name])


if __name__ == "__main__":
    main()
