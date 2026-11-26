"""Verify SQLite ordinary search against both frozen cores and separate Seahub sources."""
import argparse
from contextlib import closing
import json
from pathlib import Path
import sqlite3
from subprocess import check_output
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.parse import urlencode

from check_fileserver_seahub import HUB, OWNER, PASSWORD, request, resources
from check_fileserver_sync_client import expect
from check_sqlite_release_load import init_instance, runtime
from check_sqlite_v10 import hub
from compare_share_writes import check

READER = "sqlite-search-reader@example.test"
VIEWER = "sqlite-search-viewer@example.test"
OUTSIDER = "sqlite-search-outsider@example.test"
QUERY = "needle"
FILES = (
    ("/", "outside-needle.md"),
    ("/shared", "public-needle.txt"),
    ("/shared/test-needle-folder", "nested-needle.txt"),
    ("/shared/needle-private/deep", "user-needle.txt"),
    ("/shared/needle-private-note", "sibling-needle.txt"),
    ("/shared/needle-group", "group-needle.txt"),
)
PRIVATE = {
    "/shared/needle-private",
    "/shared/needle-private/deep/user-needle.txt",
    "/shared/needle-group",
    "/shared/needle-group/group-needle.txt",
}


def token(username):
    return request(HUB + "/api2/auth-token/",
                   body=urlencode({"username": username, "password": PASSWORD}).encode(),
                   headers={"Content-Type": "application/x-www-form-urlencoded"})["token"]


def search(repo, auth, query=QUERY, expected=200):
    params = urlencode({"repo_id": repo, "q": query})
    return hub(f"/api/v2.1/search-file/?{params}", auth, expected=expected)


def cache_count():
    return len(check_output(["redis-cli", "--scan", "--pattern", "*REPO_INVISIBLE_PATH*"],
                            text=True).splitlines())


def add_permission_fixtures(root, repo, group):
    # Set rows directly because CE does not expose the Pro folder permission write API.
    with closing(sqlite3.connect(root / "data/seafile.db")) as db, db:
        db.executemany("INSERT INTO FolderUserPerm (repo_id,path,permission,user) VALUES (?,?,?,?)",
                       [(repo, "/shared/needle-private/", "invisible", user) for user in (READER, VIEWER)])
        db.execute("INSERT INTO FolderGroupPerm (repo_id,path,permission,group_id) VALUES (?,?,?,?)",
                   (repo, "/shared/needle-group", "invisible", group))
        db.execute("INSERT INTO FolderUserPerm (repo_id,path,permission,user) VALUES (?,?,?,?)",
                   (repo, "/shared/needle-private-note", "r", READER))


def exercise(args, *, go, patched):
    with TemporaryDirectory(prefix="sf-search-", dir="/tmp") as tmp:
        workspace = Path(tmp)
        root = workspace / "server"
        init_instance(args, root, workspace)
        with resources(args, root, workspace), runtime(args, root, workspace, go=go) as (rpc, _):
            for account in (OWNER, READER, VIEWER, OUTSIDER):
                check("初始化普通用户", 0, expect(rpc, "add_emailuser", account, PASSWORD, 0, 1))
            repo = expect(rpc, "seafile_create_repo", "SQLite search", "", OWNER, None, 2, None, None)
            group = expect(rpc, "create_group", "SQLite Search Test", OWNER, None, 0)
            for member in (READER, VIEWER):
                check("加入隐藏目录权限所属群组", 0, expect(rpc, "group_add_member", group, OWNER, member))
            for parent, name in FILES:
                if parent != "/":
                    check("新建搜索文件所在目录", 0, expect(rpc, "seafile_mkdir_with_parents", repo, "/", parent.lstrip("/"), OWNER))
                check("新建搜索文件", 0, expect(rpc, "seafile_post_empty_file", repo, parent, name, OWNER))
            check("给普通用户共享原库", 0, expect(rpc, "seafile_add_share", repo, OWNER, READER, "r"))
            view = expect(rpc, "share_subdir_to_user", repo, "/shared", OWNER, VIEWER, "r", "")
            add_permission_fixtures(root, repo, group)
            reader_token, viewer_token = token(READER), token(VIEWER)
            owner_token, outsider_token = token(OWNER), token(OUTSIDER)
            search(repo, outsider_token, expected=403)
            search(repo, viewer_token, expected=403)
            search(view, outsider_token, expected=403)
            key = hub(f"/api/v2.1/repos/{repo}/repo-api-tokens/", owner_token,
                      {"app_name": "sqlite-search-check", "permission": "r"})["api_token"]
            token_result = hub("/api/v2.1/via-repo-token/search-files/?q=outside-needle", key)["data"]
            check("库令牌搜索独立可用", ["/outside-needle.md"], [item["path"] for item in token_result])
            check("冷缓存", 0, cache_count())
            if not patched:
                search(repo, reader_token, expected=500)
                check("失败未写入权限缓存", 0, cache_count())
                logs = "\n".join(path.read_text() for path in workspace.glob("*.log"))
                check("锁定 Seahub 命中 db_name 缺失", True, "No option 'db_name'" in logs)
                return {"http_cold": 500, "forbidden": 403, "repo_token_search": 200}

            raw = expect(rpc, "search_files", repo, QUERY)
            check("核心 RPC 确实包含待过滤内容", True, PRIVATE.issubset(row["path"] for row in raw))
            visible = [row for row in raw if row["path"] not in PRIVATE]
            expected = [row["path"] for row in sorted(visible, key=lambda row: (not row["is-dir"], -row["mtime"]))]
            cold = search(repo, reader_token)["data"]
            check("原库只返回可见内容且按原规则排序", expected, [row["path"] for row in cold])
            check("同名前缀不是被隐藏目录", True, "/shared/needle-private-note/sibling-needle.txt" in expected)
            check("已写入权限缓存", 1, cache_count())
            check("热缓存保持过滤和顺序", cold, search(repo, reader_token)["data"])
            check("空搜索结果", [], search(repo, reader_token, "no-such-test-file")["data"])
            projected = [path.removeprefix("/shared") for path in expected if path.startswith("/shared/")]
            virtual = search(view, viewer_token)["data"]
            check("虚拟库应用原库隐藏规则，并保留视图相对路径", projected, [row["path"] for row in virtual])
            check("虚拟库热缓存保持过滤和边界", virtual, search(view, viewer_token)["data"])
            check("普通库和虚拟库各自的权限缓存", 2, cache_count())
            # Each run checked ordering using its own fixture mtimes, which may
            # differ across the independently built C and Go repositories.
            return {"http_cold": 200, "http_warm": 200, "forbidden": 403, "repo_token_search": 200,
                    "core_rpc_matches": len(raw), "visible_paths": sorted(expected),
                    "virtual_paths": sorted(projected), "ordering_checked": True, "empty_result": True}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seahub-baseline", type=Path, required=True)
    parser.add_argument("--seahub-candidate", type=Path, required=True)
    parser.add_argument("--go-install", type=Path, required=True)
    parser.add_argument("--runtime", type=Path, required=True)
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--report", type=Path)
    opts = parser.parse_args()
    report = {}
    for go in (False, True):
        core = "Go" if go else "C"
        for patched in (False, True):
            revision = "candidate" if patched else "baseline"
            print(f"SQLite search {core} / {revision}", flush=True)
            args = SimpleNamespace(fixtures=opts.fixtures, seahub_db=None,
                                   notification=opts.go_install / "seafile/bin/notification-server",
                                   go_install=opts.go_install,
                                   baseline=opts.runtime / "c/seafile/bin/seaf-server",
                                   seahub=opts.seahub_candidate if patched else opts.seahub_baseline,
                                   seahub_python=opts.runtime / "seahub-python")
            report[core + "/" + revision] = exercise(args, go=go, patched=patched)
    check("两种核心得到相同可见路径", report["C/candidate"], report["Go/candidate"])
    output = json.dumps(report, ensure_ascii=False, indent=2)
    if opts.report:
        with opts.report.open("x", encoding="utf-8") as stream:
            stream.write(output + "\n")
    print(output, flush=True)


if __name__ == "__main__":
    main()
