"""推导回收站涉及的业务表和主键，停服后核对其它表、索引和自增计数。"""

from copy import deepcopy
import hashlib
from pathlib import Path
import re
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
# 在本次 run_path 的私有命名空间内扩充表清单，复用事务读取和 SQLite 导出。
first = SimpleNamespace(**runpy.run_path(str(HERE / "first_file_fixture.py")))
require, target = first.require, first.target
first.TABLES.update({
    "RepoTrash": "repo_id,repo_name,head_id,owner_id,size,org_id,del_time",
    "GarbageRepos": "repo_id", "RepoUserToken": "repo_id,email,token",
    "RepoTokenPeerInfo": "token,peer_id,peer_ip,peer_name,sync_time,client_ver",
    "SharedRepo": "repo_id,from_email,to_email,permission", "InnerPubRepo": "repo_id,permission",
    "RepoGroup": "repo_id,group_id,user_name,permission", "RepoHistoryLimit": "repo_id,days",
    "RepoValidSince": "repo_id,timestamp",
})
DESTROY, PRUNE = "seafile_destroy_repo", "del_repo_from_trash"
ALL, OWNER = "empty_repo_trash", "empty_repo_trash_by_owner"
RESTORE, POST = "restore_repo_from_trash", "seafile_post_empty_file"
WRITES = {DESTROY, PRUNE, ALL, OWNER, RESTORE, POST}


def stopped(api, root, db):
    if db is None:
        return (*first.stopped(api, root, db), {})
    # 只有下面逐条建模的表能变，连 DELETE 后看不到的自增计数也要保留。
    other, counters, table = [], {}, None
    for line in db.snapshot().splitlines():
        if line.startswith(b"CREATE TABLE `"):
            table = line.split(b"`")[1].decode()
        if table in first.TABLES:
            if line.startswith(f"INSERT INTO `{table}` ".encode()):
                continue
            if line.startswith(b") ENGINE="):
                counter = re.search(rb" AUTO_INCREMENT=(\d+)", line)
                counters[table] = int(counter[1]) if counter else 1
                if counter:
                    line = line.replace(counter[0], b"")
        other.append(line)
    require(counters.keys() == first.TABLES.keys(), "MySQL 回收站模式缺表")
    return first.mysql_rows(db), hashlib.sha256(b"\n".join(other)).hexdigest(), counters


def remove(rows, table, repos):
    rows[table] = [r for r in rows[table] if r[1] not in repos]


def insert(rows, counters, table, repo, *fields):
    key = counters[table] if counters else (rows[table][-1][0] + 1 if rows[table] else 1)
    if counters:
        counters[table] += 1
    # SQLite REPLACE 在删除旧行前分配 rowid，MySQL 也要推进自增主键。
    if table == "GarbageRepos":
        remove(rows, table, {repo})
    rows[table].append([key, repo, *fields])


def in_window(stamp, window):
    start, end = window
    require(all(type(t) is int for t in (start, end, stamp)) and 0 < start <= stamp <= end,
            "时间不在原客户端本次调用窗口内")
    return stamp


def destroy(rows, counters, repo, observed, window):
    if not any(r[1] == repo for r in rows["Branch"]):
        return
    views = {r[1] for r in rows["VirtualRepo"] if r[2] == repo}
    name = target(rows, "RepoInfo", repo)[2]
    head = target(rows, "Branch", repo)[3]
    owner = target(rows, "RepoOwner", repo)[2]
    size = target(rows, "RepoSize", repo)[2]
    stamp = in_window(target(observed, "RepoTrash", repo)[7], window)
    insert(rows, counters, "RepoTrash", repo, name, head, owner, size, -1, stamp)
    for table in ("Repo", "RepoHead", "Branch", "RepoOwner", "SharedRepo", "RepoGroup",
                  "InnerPubRepo", "RepoValidSince", "RepoSize", "RepoInfo", "VirtualRepo"):
        remove(rows, table, views | {repo})
    remove(rows, "RepoHistoryLimit", {repo})
    # 普通库用 MySQL 多表 DELETE，仅移除匹配到设备的令牌。SQLite 忽略该语法错误。
    if counters:
        peers = {r[1] for r in rows["RepoTokenPeerInfo"]}
        matches = {r[3] for r in rows["RepoUserToken"] if r[1] == repo and r[3] in peers}
        remove(rows, "RepoTokenPeerInfo", matches)
        rows["RepoUserToken"] = [r for r in rows["RepoUserToken"] if r[1] != repo or r[3] not in matches]
    remove(rows, "RepoUserToken", views)
    for view in views:
        insert(rows, counters, "GarbageRepos", view)


def restore(rows, counters, repo, commits):
    _, _, name, head, owner, size, _, _ = target(rows, "RepoTrash", repo)
    commit = commits[head]
    require(commit["repo_id"] == repo and commit["repo_name"] == name, "回收站与原提交不符")
    for table, values in {
        "Repo": [], "RepoOwner": [owner], "Branch": ["master", head], "RepoHead": ["master"],
        "RepoSize": [size, head], "RepoInfo": [name, commit["ctime"], 1, 0, commit["creator_name"], 0, None],
    }.items():
        insert(rows, counters, table, repo, *values)
    remove(rows, "RepoTrash", {repo})


def update(previous, counters, request, success, observed, window, commits, symbols):
    """输入只涉及单个虚拟子库。批量清理各次只命中一个可见库，缺失提交的行留在原处。"""
    method, *args = request
    if not success or method not in WRITES:
        return previous
    rows = deepcopy(previous)
    if method == DESTROY:
        destroy(rows, counters, args[0], observed, window)
    elif method == RESTORE:
        restore(rows, counters, args[0], commits)
    elif method == POST:
        repo = args[0]
        head = target(observed, "Branch", repo)[3]
        stamp = in_window(target(observed, "RepoInfo", repo)[3], window)
        target(rows, "Branch", repo)[3] = head
        target(rows, "RepoInfo", repo)[3] = stamp
        target(rows, "RepoSize", repo)[3] = head
        target(rows, "RepoFileCount", repo)[2] += 1
    else:
        targets = args if method == PRUNE else [
            r[1] for r in rows["RepoTrash"] if r[3] != symbols.get("missing_head")
            and (method == ALL or r[4] == args[0])]
        require(len(targets) <= 1, "批量标记的顺序不唯一")
        for repo in targets:
            insert(rows, counters, "GarbageRepos", repo)
            for table in ("RepoFileCount", "RepoInfo", "RepoTrash"):
                remove(rows, table, {repo})
    return rows


def stable(rows, symbols):
    # 先比较整表与主键，再给原版造数生成的 UUID、校验过的提交和秒值命名。
    aliases = {symbols[k]: "$" + k for k in ("view", "one", "same-owner", "other-owner", "view_head",
                                               "origin_head", "head", "new_head", "c_head") if k in symbols}
    result = deepcopy(rows)
    for table, entries in result.items():
        for row in entries:
            if table == "RepoTrash" and row[7] != 1:
                row[7] = "<deleted>"
                if row[1] in aliases:
                    row[3] = aliases[row[1]] + "-initial-head"
            if table == "RepoInfo" and row[1] in (symbols.get("view"), symbols.get("origin")) and (
                    "head" in symbols or "origin_head" in symbols):
                row[3] = "<commit-time>"
            row[:] = [aliases.get(value, value) for value in row]
    return result
