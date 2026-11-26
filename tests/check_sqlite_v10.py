#!/usr/bin/env python3
"""Exercise the SQLite functional coverage release on isolated, installed fixtures."""

import argparse
from contextlib import ExitStack, closing, contextmanager
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from urllib.parse import urlencode
from uuid import uuid4

from check_fileserver_seahub import (
    HUB, OWNER, PASSWORD, Device, converge, desktops, download_info, login, request,
    resources, upload, verify_stats, web_download,
)
from check_fileserver_sync_client import await_condition, expect, head, running_client
from check_sqlite_release import consumers, create, database, layout, prepare, queue, service_env
from compare_fileserver import reserve_port
from compare_permissions import call_raw, sha256 as file_sha256
from compare_share_writes import BASELINE_COMMIT, check


READER = "v10-reader@example.test"
OLD_PASSWORD = "old synthetic v10 password"
NEW_PASSWORD = "new synthetic v10 password"
FILE_CONTENT = b"v10 locked client and SQLite bytes\n" * (320 * 1024)
ADMIN = "/api/v2.1/admin"


def hub(path, token=None, fields=None, *, method=None, expected=200):
    data = json.dumps(fields).encode() if fields is not None else None
    return request(HUB + path, token=token, body=data, method=method, expected=expected,
                   headers={"Content-Type": "application/json"} if data is not None else None)


def reader_login():
    return request(HUB + "/api2/auth-token/",
                   body=urlencode({"username": READER, "password": PASSWORD}).encode(),
                   headers={"Content-Type": "application/x-www-form-urlencoded"})["token"]


def admin_and_browse(rpc, token, reader, repo, layout_path):
    check("后台列表找到样本库", True, any(row["id"] == repo for row in hub(
        ADMIN + "/libraries/?per_page=100", token)["repos"]))
    hub(ADMIN + "/libraries/", reader, expected=403)
    check("真实后台按名找到样本库", True, any(row["id"] == repo for row in hub(
        ADMIN + "/search-library/?query=v10-work", token)["repo_list"]))
    metrics = hub(ADMIN + "/sysinfo/", token)
    check("后台统计字段", True, all(type(metrics[key]) == int for key in (
        "repos_count", "total_files_count", "total_storage")))
    previous = head(layout_path, repo)
    endpoint = ADMIN + f"/libraries/{repo}/"
    updated = hub(endpoint, token, {"name": "v10-renamed", "desc": "v10 description"}, method="PUT")
    check("后台改名", "v10-renamed", updated["name"])
    check("改名推进 head", True, head(layout_path, repo) != previous)
    hub(endpoint, token, {"status": "read-only"}, method="PUT")
    hub(f"/api2/repos/{repo}/upload-link/?p=%2F", token, expected=403)
    hub(endpoint, token, {"status": "normal"}, method="PUT")
    hub(f"/api2/repos/{repo}/upload-link/?p=%2F", token)
    transfer = create(rpc, "v10-transfer")
    hub(ADMIN + f"/libraries/{transfer}/", token, {"owner": READER}, method="PUT")
    check("真实后台转让", READER, expect(rpc, "seafile_get_repo_owner", transfer))

    check("建立嵌套目录", 0, expect(rpc, "seafile_mkdir_with_parents", repo, "/", "shared/nested", OWNER))
    view = expect(rpc, "share_subdir_to_user", repo, "/shared", OWNER, READER, "r", "")
    check("共享目录浏览", [("nested", "r")], [(item["name"], item["permission"]) for item in hub(
        f"/api/v2.1/repos/{view}/dir/?p=/", reader)["dirent_list"]])
    hub(f"/api/v2.1/repos/{view}/dir/?p=/v10-missing", reader, expected=404)
    hub(f"/api/v2.1/repos/{repo}/dir/?p=/", reader, expected=403)
    check("撤回子目录共享", 0, expect(rpc, "unshare_subdir_for_user", repo, "/shared", OWNER, READER))
    check("撤回后原视图权限为空", None, expect(rpc, "check_permission", view, READER))
    return {"admin_list": 200, "admin_nonstaff": 403, "admin_search": 200, "rename": True,
            "admin_statistics": True, "status_web_upload": [403, 200], "transfer": True,
            "virtual_read": "r", "virtual_missing_path": 404, "unshared_origin": 403,
            "virtual_share_revoked": True}


def repo_token_search(repo, token):
    key = hub(f"/api/v2.1/repos/{repo}/repo-api-tokens/", token,
              {"app_name": "v10-probe", "permission": "r"})["api_token"]
    payload = hub("/api/v2.1/via-repo-token/search-files/?q=seed", key)
    check("真实库令牌返回 seed 文件", True, any(row["path"] == "/seed.md" for row in payload["data"]))
    hub(f"/api/v2.1/search-file/?{urlencode({'repo_id': repo, 'q': 'seed'})}", token, expected=500)
    return {"repo_token_search": 200, "cold_cache_user_search": 500}


def local_file(directory, name, contents):
    path = directory / name
    with path.open("xb") as target:
        target.write(contents)
    return path


def staged_import(rpc, repo, staging):
    contents = {"single.txt": b"v10 single import\n", "batch-one.txt": b"v10 first batch entry\n",
                "batch-two.txt": b"v10 second batch entry\n"}
    src = local_file(staging, "single-stage", contents["single.txt"])
    check("单项暂存文件导入", 0, expect(rpc, "seafile_post_file", repo, str(src), "/", "single.txt", OWNER))
    batch = ["batch-one.txt", "batch-two.txt"]
    paths = [str(local_file(staging, name + ".stage", contents[name])) for name in batch]
    result = expect(rpc, "seafile_post_multi_files", repo, "/", json.dumps(batch), json.dumps(paths), OWNER, 0)
    actual = [(row["name"], row["size"]) for row in json.loads(result)]
    check("批量导入回执中的文件与长度", [(name, len(contents[name])) for name in batch], actual)
    return contents


def rejected_import(rpc, workspace, staging, layout_path, repo):
    valid = local_file(staging, "accepted-for-rollback.stage", b"v10 rollback first entry")
    outside = local_file(workspace, "out-of-scope.stage", b"v10 synthetic rejected source")
    before = head(layout_path, repo)
    calls = (
        ["seafile_post_file", repo, str(outside), "/", "rejected.txt", OWNER],
        ["seafile_post_file", repo, str(valid), "/", "rejected.txt", READER],
        ["seafile_post_multi_files", repo, "/", json.dumps(["first.txt", "second.txt"]),
         json.dumps([str(valid), str(outside)]), OWNER, 0],
    )
    for call in calls:
        outcome = call_raw(rpc, call)
        check("非法暂存源或用户返回 RPC 错误", True, "err_code" in outcome)
        check("非法导入保持同一 head", before, head(layout_path, repo))
    return len(calls)


def staged_replacement_quota(rpc, token, root, staging, layout_path):
    repo = expect(rpc, "seafile_create_repo", "v10-quota", "", READER, None, 2, None, None)
    initial = b"the original fixture is longer\n"
    reduced = b"less\n"
    first = local_file(staging, "quota-original.stage", initial)
    second = local_file(staging, "quota-reduced.stage", reduced)
    name = "payload.txt"
    check("配额样本原文件导入", 0, expect(rpc, "seafile_post_file", repo, str(first), "/", name, READER))
    verify_stats(layout_path, repo, {name: initial})
    db_path = root / "seafile-data/seafile.db"
    with closing(sqlite3.connect(db_path, timeout=5)) as db, db:
        db.execute("INSERT INTO UserQuota (user, quota) VALUES (?, ?)", (READER, 1))
    try:
        sources = json.dumps([str(second)])
        result = expect(rpc, "seafile_post_multi_files", repo, "/", json.dumps([name]), sources, READER, 1)
        check("超配额的库仍可缩小现有文件", len(reduced), json.loads(result)[0]["size"])
        web_download(repo, token, name, reduced)
        verify_stats(layout_path, repo, {name: reduced})
        before = head(layout_path, repo)
        result = call_raw(rpc, ["seafile_post_multi_files", repo, "/", json.dumps(["extra.txt"]), sources, READER, 0])
        check("增加用量仍受配额约束", 519, result.get("err_code"))
        check("配额拒绝保持 head", before, head(layout_path, repo))
    finally:
        with closing(sqlite3.connect(db_path, timeout=5)) as db, db:
            db.execute("DELETE FROM UserQuota WHERE user = ?", (READER,))
    return True


def ciphertext_blocks(rpc, repo, filename):
    file_id = expect(rpc, "seafile_get_file_id_by_path", repo, "/" + filename)
    blocks = expect(rpc, "seafile_list_file_blocks", repo, file_id, 0, 0)
    return tuple(blocks.splitlines())


def password_route(repo, token, password, *, expected=200):
    return hub(f"/api/v2.1/repos/{repo}/set-password/", token, {"password": password}, expected=expected)


@contextmanager
def encrypted_client(args, workspace, label, repo, password):
    device = Device(workspace, label)
    with running_client(args.client, device.root) as (desktop, _):
        device.peer_id = expect(desktop, "seafile_get_config", "client_id")
        info = download_info(repo, login(device))
        device.worktree.mkdir()
        cloned = expect(desktop, "seafile_clone", repo, info["repo_version"], info["repo_name"],
                        str(device.worktree), info["token"], password, info["magic"], info["email"],
                        info["random_key"], info["enc_version"], json.dumps({"server_url": HUB, "is_readonly": 0}))
        check("锁定客户端克隆加密库", repo, cloned)
        # The clone RPC returns before the daemon installs the worktree monitor.
        await_condition(lambda: any(task["repo-id"] == repo and task["state"] == "done"
                                    for task in expect(desktop, "seafile_get_clone_tasks")))
        yield device


def rotate_password(args, workspace, rpc, token, repo, layout_path, verify_stale_client):
    before = head(layout_path, repo)
    route = f"/api/v2.1/repos/{repo}/set-password/"
    with ExitStack() as clients:
        existing = None
        if verify_stale_client:
            existing = clients.enter_context(encrypted_client(args, workspace, "sealed-original", repo, OLD_PASSWORD))
            converge([existing], {"sealed.txt": FILE_CONTENT})
        hub(route, token, {"old_password": "wrong synthetic password", "new_password": NEW_PASSWORD},
            method="PUT", expected=403)
        check("错误口令不更新 head", before, head(layout_path, repo))
        hub(route, token, {"old_password": OLD_PASSWORD, "new_password": NEW_PASSWORD}, method="PUT")
        check("改密推进 head", True, before != head(layout_path, repo))
        password_route(repo, token, OLD_PASSWORD, expected=400)
        password_route(repo, token, NEW_PASSWORD)
        web_download(repo, token, "sealed.txt", FILE_CONTENT)

        name = "after-password.txt"
        contents = b"v10 write after password change\n"
        if existing:
            (existing.worktree / name).write_bytes(contents)
            await_condition(lambda: bool(call_raw(rpc, ["seafile_get_file_id_by_path", repo, "/" + name]).get("ret")))
            password_route(repo, token, OLD_PASSWORD, expected=400)
            password_route(repo, token, NEW_PASSWORD)
            web_download(repo, token, name, contents)
        else:
            upload(repo, token, name, contents)
        expected = {"sealed.txt": FILE_CONTENT, name: contents}
        with encrypted_client(args, workspace, "sealed-reclone", repo, NEW_PASSWORD) as fresh:
            converge([fresh], expected)
    return expected


def encrypted_workflow(args, workspace, rpc, token, root, layout_path, verify_stale_client):
    repo = str(uuid4())
    material = expect(rpc, "generate_magic_and_random_key", 2, repo, OLD_PASSWORD)
    request_fields = {"name": "v10-encrypted", "enc_version": 2, "repo_id": repo,
                      "magic": material["magic"], "random_key": material["random-key"]}
    created = hub("/api2/repos/", token, request_fields)
    check("真实 Seahub 创建客户端加密库", (repo, 1, 2),
          (created["repo_id"], created["encrypted"], created["enc_version"]))
    created_head = head(layout_path, repo)
    hub("/api2/repos/", token, {**request_fields, "name": "v10-encrypted-duplicate"}, expected=500)
    check("重复库 ID 保留原 head", created_head, head(layout_path, repo))
    password_route(repo, token, OLD_PASSWORD)
    upload(repo, token, "sealed.txt", FILE_CONTENT)
    blocks = ciphertext_blocks(rpc, repo, "sealed.txt")
    check("多块加密文件", True, len(blocks) > 1)
    verify = rotate_password(args, workspace, rpc, token, repo, layout_path, verify_stale_client)
    check("改密保留已有密文块", blocks, ciphertext_blocks(rpc, repo, "sealed.txt"))
    before = head(layout_path, repo)
    tokens = "SELECT COUNT(*) FROM RepoUserToken WHERE repo_id = ?"
    check("迁移前有现存同步令牌", True, database(root, tokens, (repo,))[0][0] > 0)
    check("升级加密口令摘要", 0, expect(rpc, "seafile_upgrade_repo_pwd_hash_algorithm", repo, OWNER,
                                         NEW_PASSWORD, "pbkdf2_sha256", "2000"))
    check("迁移摘要撤销旧令牌", [(0,)], database(root, tokens, (repo,)))
    check("升级摘要推进 head", True, before != head(layout_path, repo))
    check("迁移摘要保留已写密文块", blocks, ciphertext_blocks(rpc, repo, "sealed.txt"))
    password_route(repo, token, NEW_PASSWORD)
    web_download(repo, token, "sealed.txt", FILE_CONTENT)
    return repo, verify, {"client_encrypted_create": 200, "duplicate_create": 500,
                          "wrong_password_change": 403, "old_password_after_change": 400,
                          "new_password_reclone": True, "ciphertext_unchanged": True,
                          "password_hash_upgrade": "pbkdf2_sha256", "hash_revokes_sync_tokens": True,
                          "sha256": sha256(FILE_CONTENT).hexdigest()}


def read_back(token, repo, files):
    for name, contents in files.items():
        web_download(repo, token, name, contents)
    return {name: sha256(contents).hexdigest() for name, contents in files.items()}


def lock_protected_read(root, repo, token):
    with closing(sqlite3.connect(root / "seafile-data/seafile.db", timeout=5)) as writer:
        writer.execute("BEGIN IMMEDIATE")
        web_download(repo, token, "seed.md", b"v10 visible seed\n")
        writer.rollback()


def exercise(args, workspace, implementation):
    root = workspace / "instance root"
    port = reserve_port({8000, 8082, 8083})
    go, baseline, build, _, _ = prepare(args, root, port)
    target = go if implementation == "go" else baseline
    paths = layout(root, workspace / "rpc layout")
    staging = root / "staged-import"
    staging.mkdir(mode=0o700, exist_ok=True)
    args.notification = go.version / "seafile/bin/notification-server"
    env = service_env(args)
    observed, differences = {}, {}
    with resources(args, root, workspace):
        with baseline.running(env) as rpc:
            check("C 初始化管理员", 0, expect(rpc, "add_emailuser", OWNER, PASSWORD, 1, 1))
            check("C 初始化普通用户", 0, expect(rpc, "add_emailuser", READER, PASSWORD, 0, 1))
            repo = create(rpc, "v10-work")
        target.configure()
        check("安装版已停止", "stopped", json.loads(target.invoke("status", env))["state"])
        with target.running(env) as rpc, consumers(args, target, workspace, "functional", env, port):
            check("安装版已运行", "running", json.loads(target.invoke("status", env))["state"])
            admin, reader = login(), reader_login()
            observed.update(admin_and_browse(rpc, admin, reader, repo, paths))
            normal_files = {"seed.md": b"v10 visible seed\n"}
            upload(repo, admin, "seed.md", normal_files["seed.md"])
            lock_protected_read(root, repo, admin)
            observed["read_with_reserved_writer"] = True
            observed.update(repo_token_search(repo, admin))
            devices = [Device(workspace, "left"), Device(workspace, "right")]
            with desktops(args, devices) as clients:
                for device, client in zip(devices, clients, strict=True):
                    device.clone(client, repo)
                converge(devices, normal_files)
                await_condition(lambda: all(device.notification_connected() for device in devices))
                normal_files.update(staged_import(rpc, repo, staging))
                converge(devices, normal_files)
                verify_stats(paths, repo, normal_files)
                observed["staged_import_synced"] = read_back(admin, repo, normal_files)
            if implementation == "go":
                differences["rejected_staging_requests"] = rejected_import(rpc, workspace, staging, paths, repo)
                differences["shrinking_replacement_with_full_quota"] = staged_replacement_quota(
                    rpc, reader, root, staging, paths)
            encrypted, encrypted_files, crypto = encrypted_workflow(args, workspace, rpc, admin, root, paths,
                                                                    verify_stale_client=implementation == "go")
            observed.update(crypto)
            before = (head(paths, repo), head(paths, encrypted))
            if implementation == "go":
                await_condition(lambda: queue(root) == [])
                differences["old_client_preserves_rotated_password"] = True
        with target.running(env) as rpc, consumers(args, target, workspace, "restart", env, port):
            check("重启保留两个仓库 head", before, (head(paths, repo), head(paths, encrypted)))
            admin = login()
            password_route(encrypted, admin, NEW_PASSWORD)
            observed["restart"] = read_back(admin, encrypted, encrypted_files)
        baseline.configure()
        for selected in (repo, encrypted):
            output = baseline.invoke("fsck", env, "--", "-s", selected)
            check("锁定 fsck 未报告缺损", False, any(word in output for word in (" is missing", " is corrupted", " is damaged")))
        with baseline.running(env) as rpc, consumers(args, baseline, workspace, "takeover", env, port):
            check("C 接管保留两个仓库 head", before, (head(paths, repo), head(paths, encrypted)))
            admin = login()
            password_route(encrypted, admin, NEW_PASSWORD)
            observed["c_takeover_plain"] = read_back(admin, repo, normal_files)
            observed["c_takeover_encrypted"] = read_back(admin, encrypted, encrypted_files)
            continued = b"v10 locked C continues writing to migrated encryption format\n"
            upload(encrypted, admin, "c-continued.txt", continued)
            web_download(encrypted, admin, "c-continued.txt", continued)
            observed["c_continued_sha256"] = sha256(continued).hexdigest()
    return observed, differences, build


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixtures", "archive", "c-dir", "seahub", "seahub-python", "dav-python", "client", "report"):
        parser.add_argument("--" + name, required=True, type=lambda value: Path(value).absolute())
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--dav-pythonpath", required=True)
    parser.add_argument("--control-only", action="store_true")
    args = parser.parse_args()
    runs = {}
    report = {"c_source": BASELINE_COMMIT, "c_binary_sha256": file_sha256(args.c_dir / "seafile/bin/seaf-server"),
              "go_build": None, "archive_sha256": args.sha256, "matches": None, "observed": runs}
    labels = ("c-first", "c-repeat") if args.control_only else ("c-first", "c-repeat", "go")
    with args.report.open("x", encoding="utf-8") as output:
        try:
            for name in labels:
                print(f"SQLite v10 回放 {name}", flush=True)
                with TemporaryDirectory(prefix="sf-v10-", dir="/tmp") as directory:
                    observed, differences, build = exercise(args, Path(directory), "go" if name == "go" else "c")
                runs[name] = {"observed": observed, "go_specific": differences}
                report["go_build"] = build
            for name in labels[1:]:
                check(f"v10 {name} 规范化对拍", runs["c-first"]["observed"], runs[name]["observed"])
            report["matches"] = len(runs["c-first"]["observed"])
        finally:
            json.dump(report, output, ensure_ascii=False, indent=2)
            output.write("\n")
    print(f"v10 规范化观察 {report['matches']} 项通过", flush=True)


if __name__ == "__main__":
    main()
