"""从原库目录推导虚拟库提交与分享行，校验即时结果和停服后的完整副本。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
from uuid import UUID

HERE = Path(__file__).resolve().parent
plan = SimpleNamespace(**runpy.run_path(str(HERE / "directory_shares_plan.py")))
fx, require, share = plan.fx, plan.require, plan.share
sql, target, v1 = fx.sql, fx.target, fx.v1


def faults(root, db, *, remove=False):
    statements = []
    for table, field, denied, held in (
        ("SharedRepo", "to_email", f"'{plan.REJECT}'", f"'{plan.LOCKED}'"),
        ("RepoGroup", "group_id", "900", str(plan.MAX_GROUP)),
    ):
        for action in ("INSERT", "UPDATE", "DELETE"):
            name = f"reject_{table}_{action}"
            prefix = f"CREATE TRIGGER {name} BEFORE {action} ON {table}"
            condition = f"NEW.{field}={denied}" if action == "INSERT" else f"OLD.{field}={held}"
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


def seed_roots(seed, symbols):
    # 两个源库由原版独立写成。先验证冻结 v6 的根和目录，再用源目录 ID 复算每个视图提交。
    origin = symbols["origin"]
    result = {}
    for repo, names, subdir in ((origin, ["team", "sibling"], "nested"), (plan.PRIVATE, ["fault"], "group")):
        head = target(seed.rows, "Branch", repo)[3]
        commit = fx.commit(seed.root, repo, head)
        top = json.loads(fx.object_data(seed.root, repo, "fs", commit["root_id"]))["dirents"]
        child = json.loads(fx.object_data(seed.root, repo, "fs", top[0]["id"]))["dirents"]
        require([d["name"] for d in top] == names and [d["name"] for d in child] == [subdir]
                and all(d["mode"] == 0o40000 for d in [*top, *child])
                and child[0]["id"] == v1.ZERO and top[-1]["id"] == (v1.ZERO if repo == origin else top[0]["id"]),
                "原版造数目录或子目录不符")
        require(commit["ctime"] == target(seed.rows, "RepoInfo", repo)[3]
                and commit["creator_name"] == target(seed.rows, "RepoOwner", repo)[2] == share.OWNER,
                "原版造数提交与摘要不符")
        if repo == origin:
            require(head == symbols["origin_head"] and commit["description"] == 'Added directory "sibling"',
                    "原版 v6 根提交不符")
        else:
            symbols["private_head"] = head
        for entry in top:
            result[repo, "/" + entry["name"]] = entry["id"]
        result[repo, "/" + names[0] + "/" + subdir] = child[0]["id"]
    seed.info.update(head=symbols["origin_head"], team_root=result[origin, "/team"],
                     private_head=symbols["private_head"], fault_root=result[plan.PRIVATE, "/fault"])
    return result


def view_commit(repo, root, title, stamp):
    obj = {
        "commit_id": "", "root_id": root, "repo_id": repo, "creator_name": share.OWNER, "creator": v1.ZERO,
        "description": title, "ctime": stamp, "parent_id": None, "second_parent_id": None,
        "repo_name": title, "repo_desc": title, "repo_category": None, "no_local_history": 1, "version": 1,
    }
    obj["commit_id"] = v1.commit_id(json.dumps(obj).encode())
    return obj


def change(rows, counters, request, item, symbols):
    method, repo, path, owner, recipient, *rest = request
    user = method in (plan.USER, plan.SET_USER, plan.DEL_USER)
    table = "SharedRepo" if user else "RepoGroup"
    if "err_code" in item["raw"]:
        # MySQL 唯一键冲突会消耗自增号。BEFORE 触发器拒绝发生得更早。
        if counters and item["name"] == "duplicate-group":
            counters[table] += 1
        return
    if method in (plan.USER, plan.GROUP):
        view = symbols[item["raw"]["ret"][1:]]
        fields = [owner.lower(), recipient.lower()] if user else [recipient, owner]
        if user and any(r[1:4] == [view, *fields] for r in rows[table]):
            return
        sql.insert(rows, counters, table, view, *fields, rest[0])
        return
    path = "/" + path.strip("/")
    views = {r[1] for r in rows["VirtualRepo"] if r[2:4] == [repo, path]}
    # 更新个人权限时 C 小写化两个邮箱；撤销和组操作保留原文，由后端排序规则决定匹配。
    def equal(a, b):
        return a.lower() == b.lower() if counters or method == plan.SET_USER else a == b

    for row in list(rows[table]):
        grantor, target_id = row[2:4] if user else [row[3], row[2]]
        if (row[1] in views and equal(grantor, owner)
                and (equal(target_id, recipient) if user else target_id == recipient)):
            if rest:
                row[4] = rest[0]
            else:
                rows[table].remove(row)


def objects(api, root):
    storage = root / "seafile-data/storage"
    return {p.relative_to(storage).as_posix(): api.file_sha256(p) for p in storage.rglob("*") if p.is_file()}


class State:
    def __init__(self, api, seed, symbols):
        self.rows, self.counters = deepcopy(seed.rows), seed.counters.copy()
        self.symbols = symbols.copy()
        self.files, self.roots = objects(api, seed.root), seed.roots
        self.views = {}

    def publish(self, alias, request, call):
        _, origin, path, *_ = request
        path = "/" + path.strip("/")
        if origin == self.symbols.get("virtual"):
            origin, path = self.symbols["origin"], "/team" + path
        observed = call["rows"]
        mappings = [r for r in observed["VirtualRepo"] if r[2:4] == [origin, path]]
        require(len(mappings) == 1, f"{alias} 未留下唯一虚拟库映射")
        repo = mappings[0][1]
        require(str(UUID(repo)) == repo and UUID(repo).version == 4 and not any(r[1] == repo for r in self.rows["Repo"])
                and self.symbols.setdefault(alias, repo) == repo, f"{alias} 新库 ID 或返回值不符")
        stamp = sql.in_window(target(observed, "RepoInfo", repo)[3], call["window"])
        title, root = path.rsplit("/", 1)[1], self.roots[origin, path]
        obj = view_commit(repo, root, title, stamp)
        base = target(self.rows, "Branch", origin)[3]
        head = obj["commit_id"]
        self.files[f"commits/{repo}/{head[:2]}/{head[2:]}"] = hashlib.sha256(json.dumps(obj).encode()).hexdigest()
        self.views[alias] = {"repo": repo, "origin": origin, "path": path, "base": base, "root": root,
                             "head": head, "ctime": stamp, "window": call["window"]}
        for table, fields in {
            "VirtualRepo": [origin, path, base], "Repo": [], "RepoHead": ["master"], "Branch": ["master", head],
            "RepoOwner": [share.OWNER], "RepoInfo": [title, stamp, 1, 0, share.OWNER, 0, None],
            "RepoSize": [0, head], "RepoFileCount": [0],
        }.items():
            sql.insert(self.rows, self.counters, table, repo, *fields)

    def apply(self, server, db, request, item, call):
        before = self.rows
        if alias := item.get("capture") or item.get("residual"):
            self.rows = deepcopy(before)
            self.publish(alias, request, call)
        if request[0] in plan.WRITES:
            change(self.rows, self.counters, request, item, self.symbols)
        fx.settled(server, db, before, self.rows, call["rows"], item["name"])

    def stable(self, api):
        # 先逐张表和主键精确比较，再按仓库替换已验证的秒值、提交和 UUID。
        ids = {self.symbols["origin"]: "$origin", plan.PRIVATE: "$private"}
        ids.update({v["repo"]: "$" + alias for alias, v in self.views.items()})
        rows = deepcopy(self.rows)
        for table, entries in rows.items():
            for row in entries:
                if row[1] not in ids:
                    continue
                row[1] = ids[row[1]]
                if table == "VirtualRepo":
                    row[2] = ids[row[2]]
                    row[4] = row[2] + "_head"
                if table in ("Branch", "RepoSize"):
                    row[3] = row[1] + "_head"
                if table == "RepoInfo":
                    row[3] = "<commit-time>"
        return api.digest(rows)

    def export(self, api, after, db, schema, frames):
        rows, other, keys = sql.stopped(api, after, db)
        require((rows, other, keys) == (self.rows, schema, self.counters), "停服后业务行、模式或自增计数不符")
        require(objects(api, after) == self.files, "新增提交、对象原文或存储归属不符")
        return {"storage": share.data.storage(api, after), "rows_sha256": api.digest(rows),
                "other_sha256": other, "counters_sha256": api.digest(keys), "frames_sha256": api.digest(frames),
                "views": self.views.copy()}
