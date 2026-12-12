"""按原版的提交格式、所有者比较和清理范围推导每一步的预期副作用。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
fx = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_fixture.py")))
sql, require, target = fx.sql, fx.require, fx.target
REJECT = "reject@example.test"
STALE = "stale-summary"
DESCRIPTION = "Changed library name or description"


def faults(root, db, *, remove=False):
    """仅命中特定值，停服后移除。两个触发器分别验证写失败和发布后的部分成功。"""
    statements = []
    for op, table, condition in (
        ("INSERT", "RepoOwner", f"NEW.owner_id='{REJECT}'"),
        ("UPDATE", "RepoInfo", f"NEW.name='{STALE}'"),
    ):
        name = "reject_" + table
        prefix = f"CREATE TRIGGER {name} BEFORE {op} ON {table}"
        if remove:
            statements.append("DROP TRIGGER " + name)
        elif db is None:
            statements.append(prefix + f" WHEN {condition} BEGIN SELECT RAISE(ABORT,'fixture'); END")
        else:
            statements.append(prefix + f" FOR EACH ROW BEGIN IF {condition} THEN "
                              "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='fixture'; END IF; END")
    if db is None:
        fx.cc.seed_rows(root, None, {"seed": [{"sql": s, "params": []} for s in statements]})
    else:
        db._admin(("USE seafile_db;\nDELIMITER $$\n" + "$$\n".join(statements) + "$$\nDELIMITER ;\n").encode())


def transfer(rows, counters, repo, email):
    owners = [r for r in rows["RepoOwner"] if r[1] == repo]
    require(len(owners) <= 1, "重复所有者行")
    if owners and owners[0][2].lower() == email:
        return
    # SQLite REPLACE 的新键由删除前的最大 rowid 决定，MySQL 使用表的自增计数。
    sql.insert(rows, counters, "RepoOwner", repo, email)
    if not owners:
        return
    rows["RepoOwner"].remove(owners[0])
    views = {r[1] for r in rows["VirtualRepo"] if r[2] == repo}
    require(len(views) <= 1, "测试只允许单个关联虚拟库，避免多库删除次序不稳定")
    for table in ("SharedRepo", "RepoGroup", "InnerPubRepo", "VirtualRepo"):
        sql.remove(rows, table, views | {repo})
    # 直接转移虚拟库时保留其活动行。转移原库则清掉关联虚拟库，但保留文件计数与对象。
    for table in ("Repo", "Branch", "RepoHead", "RepoOwner", "RepoUserToken", "RepoValidSince",
                  "RepoSize", "RepoInfo"):
        sql.remove(rows, table, views)
    for view in views:
        sql.insert(rows, counters, "GarbageRepos", view)


def encoded(commit):
    return json.dumps(commit, ensure_ascii=False).encode()


def edited(parent, name, desc, user, stamp):
    obj = parent.copy()
    obj.update(parent_id=parent["commit_id"], description=DESCRIPTION, ctime=stamp,
               repo_name=parent["repo_name"] if name is None else name,
               repo_desc=parent["repo_desc"] if desc is None else desc,
               creator_name=parent["creator_name"].lower() if user is None else user)
    obj["commit_id"] = fx.v1.commit_id(encoded(obj))
    return obj


def objects(api, root):
    storage = root / "seafile-data/storage"
    return {p.relative_to(storage).as_posix(): api.file_sha256(p) for p in storage.rglob("*") if p.is_file()}


class State:
    def __init__(self, api, seed, symbols):
        self.rows, self.counters = deepcopy(seed.rows), seed.counters.copy()
        self.symbols = symbols
        self.origin, self.other = symbols["origin"], symbols["other"]
        self.files = objects(api, seed.root)
        self.commits = {self.origin: seed.history.commits[-1],
                        self.other: fx.commit(seed.root, self.other, symbols["other_head"])}
        self.updates = []

    def publish(self, label, request, window, stamp, *, collision=False):
        _, repo, name, desc, user = request
        parent = self.commits[repo]
        obj = edited(parent, name, desc, user, sql.in_window(stamp, window))
        head = obj["commit_id"]
        path = f"commits/{repo}/{head[:2]}/{head[2:]}"
        require((path in self.files) == collision, f"{label} 意外碰撞或未发生碰撞")
        if collision:
            require(parent["commit_id"] == head and parent["repo_name"] != name, "同秒编辑未命中前一次提交")
            # 原版返回成功并再次推送相同 head，但会沿用首份对象和父链。
            obj = parent
        else:
            self.files[path] = hashlib.sha256(encoded(obj)).hexdigest()
            self.commits[repo] = obj
        target(self.rows, "Branch", repo)[3] = head
        if name != STALE:
            summary = target(self.rows, "RepoInfo", repo)
            summary[2:7] = [obj["repo_name"], stamp, 1, 0, obj["creator_name"].lower()]
        self.updates.append({"name": label, "repo": repo, "head": head, "parent": obj["parent_id"],
                             "root": obj["root_id"], "ctime": stamp, "window": window,
                             "collision": collision, "summary_updated": name != STALE})
        return self.updates[-1]

    def check_rows(self, api, actual, label):
        diff = [table for table in self.rows if self.rows[table] != actual.get(table)]
        require(not diff and actual.keys() == self.rows.keys(), f"{label} 业务行或主键不符，涉及 {diff}")
        # 先逐值验证，再只替换造数 UUID、关联 ID、已按输入重算的新 head 与秒值。
        rows = sql.stable(actual, self.symbols)
        for update in self.updates:
            repo = update["repo"]
            branch = target(rows, "Branch", repo)
            if branch[3] == update["head"]:
                branch[3] = "$" + update["name"]
                target(rows, "RepoInfo", repo)[3] = "<commit-time>"
        return api.digest(rows)

    def export(self, api, after, db, schema, frames):
        rows, other, keys = sql.stopped(api, after, db)
        require((rows, other, keys) == (self.rows, schema, self.counters), "停服后业务行、模式或自增计数不符")
        require(objects(api, after) == self.files, "对象原字节、父链、路径或数量不符")
        head = self.commits[self.origin]
        require(all(target(rows, "Branch", rid)[3] == obj["commit_id"] for rid, obj in self.commits.items()),
                "停服分支未指向预期提交")
        return {"storage": fx.share.data.storage(api, after), "rows_sha256": api.digest(rows),
                "other_sha256": other, "counters_sha256": api.digest(keys), "frames_sha256": api.digest(frames),
                "head": head["commit_id"], "parent": head["parent_id"], "root": head["root_id"],
                "collision_head": self.commits[self.other]["commit_id"],
                "size_head": target(rows, "RepoSize", self.origin)[3], "payload_sha256": fx.PAYLOAD}
