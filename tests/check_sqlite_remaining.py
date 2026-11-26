#!/usr/bin/env python3
"""Compare SQLite template and encrypted virtual-library behavior on installed services."""

import argparse
from contextlib import closing
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from urllib.parse import urlencode

from check_fileserver_seahub import FILES, OWNER, PASSWORD, converge, login, request, resources, upload, web_download
from check_fileserver_sync_client import await_condition, expect, head
from check_sqlite_release import install_archive
from check_sqlite_release_load import executable, init_instance, runtime
from check_sqlite_v10 import FILE_CONTENT, OLD_PASSWORD, READER, ciphertext_blocks, encrypted_client, hub, password_route, reader_login
from compare_permissions import call_raw, sha256 as file_digest
from compare_share_writes import BASELINE_COMMIT, check


TEMPLATE_CONTENT = b"SQLite library template\n"
VIEW_CONTENT = b"written through the encrypted directory view\n"
CONTINUED_CONTENT = b"locked C writes after SQLite handoff\n"
DEFAULT_ROUTE = "/api/v2.1/admin/system-library/"


def seed_accounts(rpc, *, reader=False):
    check("创建合成管理员", 0, expect(rpc, "add_emailuser", OWNER, PASSWORD, 1, 1))
    if reader:
        check("创建无共享权限的账号", 0, expect(rpc, "add_emailuser", READER, PASSWORD, 0, 1))


def log_processes(pids):
    print(json.dumps({"executables": {name: str(executable(pid)) for name, pid in pids.items()}}), flush=True)


def template_id(rpc):
    return call_raw(rpc, ["get_system_default_repo_id"]).get("ret")


def read_template(rpc, repo, path, content):
    file_id = expect(rpc, "seafile_get_file_id_by_path", repo, path)
    token = expect(rpc, "seafile_web_get_access_token", repo, file_id, "download", "system", 0)
    actual = request(FILES + f"/files/{token}/{Path(path).name}")
    check(f"模板文件 {path} 摘要", sha256(content).hexdigest(), sha256(actual).hexdigest())


def template_workflow(args, workspace, *, go):
    root = workspace / "server"
    init_instance(args, root, workspace)
    core = root / "data/seafile.db"
    with closing(sqlite3.connect(core)) as db, db:
        db.execute("DELETE FROM SystemInfo WHERE info_key = 'default_repo_id'")
    source = root / "data/library-template"
    (source / "help").mkdir(parents=True)
    (source / "empty").mkdir()
    (source / "help/guide.txt").write_bytes(TEMPLATE_CONTENT)
    with resources(args, root, workspace):
        with runtime(args, root, workspace, go=go) as (rpc, pids):
            log_processes(pids)
            seed_accounts(rpc)
            await_condition(lambda: template_id(rpc) and call_raw(
                rpc, ["seafile_get_file_id_by_path", template_id(rpc), "/help/guide.txt"]).get("ret"))
            selected = template_id(rpc)
            response = hub(DEFAULT_ROUTE, login())
            check("真实后台模板库", (selected, "My Library Template"), (response["id"], response["name"]))
            with closing(sqlite3.connect(core.as_uri() + "?mode=ro", uri=True)) as db:
                check("系统模板所有者", [("System",)], db.execute(
                    "SELECT owner_id FROM RepoOwner WHERE repo_id = ?", (selected,)).fetchall())
            check("模板空目录已导入", True, bool(expect(rpc, "seafile_get_dir_id_by_path", selected, "/empty")))
            read_template(rpc, selected, "/help/guide.txt", TEMPLATE_CONTENT)
            check("模板已有修改", 0, expect(rpc, "seafile_post_empty_file", selected, "/", "admin-edit.txt", "system"))
            edited_head = head(root, selected)
        (source / "help/guide.txt").write_bytes(b"changed on disk after initialization\n")
        with runtime(args, root, workspace, go=go) as (rpc, _):
            check("重启保留模板库", (selected, edited_head), (template_id(rpc), head(root, selected)))
            read_template(rpc, selected, "/help/guide.txt", TEMPLATE_CONTENT)
        if go:
            with runtime(args, root, workspace, go=False) as (rpc, _):
                check("C 接管保留 Go 模板库", selected, template_id(rpc))
                read_template(rpc, selected, "/help/guide.txt", TEMPLATE_CONTENT)
                check("C 继续修改 Go 模板库", 0,
                      expect(rpc, "seafile_post_empty_file", selected, "/", "c-edit.txt", "system"))
    return {"admin_template": True, "nested_template_sha256": sha256(TEMPLATE_CONTENT).hexdigest(), "restart_edit": True}


def create_view(origin, token, password, *, expected=200):
    query = urlencode({"p": "/scope", "name": "SQLite encrypted directory", "password": password})
    return hub(f"/api2/repos/{origin}/dir/sub_repo/?{query}", token, expected=expected)


def projected_file(rpc, repo, path):
    return call_raw(rpc, ["seafile_get_file_id_by_path", repo, path]).get("ret")


def encrypted_workflow(args, workspace, *, go):
    root = workspace / "server"
    init_instance(args, root, workspace)
    with resources(args, root, workspace):
        with runtime(args, root, workspace, go=go) as (rpc, pids):
            log_processes(pids)
            seed_accounts(rpc, reader=True)
            auth = login()
            created = hub("/api2/repos/", auth, {"name": "SQLite password-only library", "passwd": OLD_PASSWORD})
            origin = created["repo_id"]
            check("密码直建的加密版本", (1, 2), (created["encrypted"], created["enc_version"]))
            with encrypted_client(args, workspace, "origin-desktop", origin, OLD_PASSWORD) as device:
                (device.worktree / "scope").mkdir()
                (device.worktree / "scope" / "inside.txt").write_bytes(FILE_CONTENT)
                (device.worktree / "adjacent.txt").write_bytes(b"outside the requested virtual directory\n")
                await_condition(lambda: projected_file(rpc, origin, "/scope/inside.txt") and
                                projected_file(rpc, origin, "/adjacent.txt"))
            before = head(root, origin)
            create_view(origin, reader_login(), OLD_PASSWORD, expected=403)
            create_view(origin, auth, "", expected=400)
            create_view(origin, auth, "wrong SQLite fixture password", expected=400)
            check("拒绝新建视图保留原库 head", before, head(root, origin))
            view = create_view(origin, auth, OLD_PASSWORD)["sub_repo_id"]
            check("重复目录请求复用虚拟库", view, create_view(origin, auth, OLD_PASSWORD)["sub_repo_id"])
            check("虚拟库路径隔离", None, projected_file(rpc, view, "/adjacent.txt"))
            view_content = {"inside.txt": FILE_CONTENT, "projected.txt": VIEW_CONTENT}
            with encrypted_client(args, workspace, "view-desktop", view, OLD_PASSWORD) as device:
                converge([device], {"inside.txt": FILE_CONTENT})
                (device.worktree / "projected.txt").write_bytes(VIEW_CONTENT)
                await_condition(lambda: projected_file(rpc, origin, "/scope/projected.txt"))
                converge([device], view_content)
            blocks = ciphertext_blocks(rpc, view, "inside.txt")
            check("加密目录样本包含多个块", True, len(blocks) > 1)
            password_route(origin, auth, OLD_PASSWORD)
            web_download(origin, auth, "scope/projected.txt", VIEW_CONTENT)
        with runtime(args, root, workspace, go=go) as (rpc, _):
            with encrypted_client(args, workspace, "view-fresh-desktop", view, OLD_PASSWORD) as device:
                converge([device], view_content)
            check("重启保留加密块", blocks, ciphertext_blocks(rpc, view, "inside.txt"))
        with runtime(args, root, workspace, go=False) as (rpc, _):
            auth = login()
            password_route(view, auth, OLD_PASSWORD)
            web_download(view, auth, "inside.txt", FILE_CONTENT)
            upload(view, auth, "c-continued.txt", CONTINUED_CONTENT)
            password_route(origin, auth, OLD_PASSWORD)
            await_condition(lambda: projected_file(rpc, origin, "/scope/c-continued.txt"))
            web_download(origin, auth, "scope/c-continued.txt", CONTINUED_CONTENT)
    return {"password_only_create": 200, "encrypted_view": 200, "desktop_clone_and_reclone": True,
            "view_file_sha256": sha256(FILE_CONTENT).hexdigest(), "c_continue_sha256": sha256(CONTINUED_CONTENT).hexdigest()}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("fixtures", "archive", "baseline", "seahub", "seahub-python", "client", "report"):
        parser.add_argument("--" + name, required=True, type=lambda value: Path(value).absolute())
    parser.add_argument("--sha256", required=True)
    parser.add_argument("--scenario", choices=("all", "base-commit", "template", "encryption"), default="all")
    args = parser.parse_args()
    args.seahub_db = None
    report = {"c_source": BASELINE_COMMIT, "c_binary_sha256": file_digest(args.baseline),
              "archive_sha256": args.sha256, "scenarios": {}}
    with args.report.open("x", encoding="utf-8") as output, TemporaryDirectory(prefix="sf-remaining-", dir="/tmp") as directory:
        workspace = Path(directory)
        try:
            args.go_install = workspace / "installed"
            report["go_build"] = install_archive(args.archive, args.sha256, args.go_install)
            args.notification = args.go_install / "seafile/bin/notification-server"
            if args.scenario in ("all", "base-commit"):
                from check_sqlite_remaining_base import check_base_commit

                print("SQLite set_base_commit 和 GC 回放", flush=True)
                report["scenarios"]["base_commit"] = check_base_commit(args, args.go_install)
            for name, workflow in (("template", template_workflow), ("encryption", encrypted_workflow)):
                if args.scenario not in ("all", name):
                    continue
                observed = {}
                report["scenarios"][name] = observed
                for role in ("c", "go"):
                    print(f"SQLite {name} {role} 回放", flush=True)
                    selected = workspace / f"{name}-{role}"
                    selected.mkdir()
                    observed[role] = workflow(args, selected, go=role == "go")
                check(f"{name} 规范化对拍", observed["c"], observed["go"])
        finally:
            json.dump(report, output, ensure_ascii=False, indent=2)
            output.write("\n")


if __name__ == "__main__":
    main()
