"""从请求内容、原版时钟和冻结输入推导提交、目录、块、业务表和统计主键。"""

from copy import deepcopy
import json
from pathlib import Path
import runpy
import time
from types import SimpleNamespace

sync = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("sync_access_rows.py"))))
sql, target, require = sync.sql, sync.target, sync.require
first, v1 = sql.first, sql.first.v1
STATS = ("RepoSize", "RepoFileCount")


def description(step):
    http = step["http"]
    if http["path"].startswith("/update-"):
        return f'Modified "{step["writes"][0]["name"]}"'
    # 原版以逆序列表的首个原始文件名生成描述，重名改写仅影响目录项和回执。
    names = [part["filename"] for part in http["multipart"] if "filename" in part]
    require(len(names) == len(step["writes"]), "写入数与实际上传文件数不同")
    more = f" and {len(names) - 1} more files" if len(names) > 1 else ""
    return f'Added "{names[-1]}"{more}.'


class History(v1.History):
    def save(self, stamp, desc):
        require(not self.commits or stamp >= self.commits[-1]["ctime"], "提交时间倒退")
        root = self.directory(self.entries) if self.entries else v1.ZERO
        commit = {
            "commit_id": "", "root_id": root, "repo_id": self.repo,
            "creator_name": v1.OWNER, "creator": v1.ZERO, "description": desc,
            "ctime": stamp, "parent_id": self.head if self.commits else None, "second_parent_id": None,
            "repo_name": "v7 upload", "repo_desc": "transfer fixture", "repo_category": None,
            "no_local_history": 1, "version": 1,
        }
        commit["commit_id"] = v1.commit_id(json.dumps(commit).encode())
        self.store("commits", json.dumps(commit, ensure_ascii=False).encode())
        self.commits.append(commit)

    def publish(self, step, record, stamp):
        sql.in_window(stamp, record["window"])
        entries = {entry["name"]: entry for entry in self.entries}
        for write in step["writes"]:
            name, content = write["name"], write["text"].encode()
            mtime = write["mtime"]
            if mtime is None:
                mtime = sql.in_window(record["files"][name]["mtime"], [record["window"][0], stamp])
            oid = v1.ZERO
            if content:
                self.store("blocks", content)
                oid = self.store("fs", v1.fs_bytes(v1.file_object(content)))
            entries[name] = {"id": oid, "mode": 0o100644, "modifier": v1.OWNER, "mtime": mtime,
                             "name": name, "size": len(content)}
        self.entries = [entries[name] for name in sorted(entries, reverse=True)]
        self.save(stamp, description(step))

    def check_view(self, head, files):
        require(head == self.head, "实际 master 与推导的提交 ID 不符")
        expected = {e["name"]: {key: e[key] for key in ("id", "size", "mtime")} for e in self.entries}
        require(files == expected, "实际文件、大小、ID 或修改时间与写入不符")


def setup(api, root, db, report, before, template):
    h = History(report["captures"]["repo"])
    rows, other, keys = sql.stopped(api, root, db)
    stamp = sql.in_window(target(rows, "RepoInfo", h.repo)[3], report["setup_window"])
    h.save(stamp, "Created library")
    h.check_view(report["captures"]["head"], report["files"])
    expected, old, counters = before
    for table, fields in {
        "Repo": [], "RepoOwner": [v1.OWNER], "RepoHead": ["master"], "Branch": ["master", h.head],
        "RepoInfo": ["v7 upload", stamp, 1, 0, v1.OWNER, 0, None],
    }.items():
        sql.insert(expected, counters, table, h.repo, *fields)
    require((rows, other, keys) == (expected, old, counters), "原版建库后业务行、模式或主键不符")
    remaining = h.verify(root)
    require(api.digest(remaining) == template["sha256"], "原版建库影响 v2 存储对象")
    return h, remaining


def settle(server, db, observed, expected, previous):
    """只允许统计事务处于写前或写后状态。轮询时不重复发送上传请求。"""
    pending = {**expected, **{table: previous[table] for table in STATS}}
    polls, deadline = 0, time.monotonic() + 30
    while observed != expected:
        changed = [t for t in expected if observed.get(t) != expected[t]]
        require(observed == pending, f"业务表行、主键或统计结果不符 {changed}")
        if time.monotonic() >= deadline:
            raise TimeoutError("文件数和库容量统计未追上 master")
        time.sleep(0.1)
        polls += 1
        if db:
            stats = first.mysql_rows(db)
        else:
            queries = {t: q for t, q in first.sqlite_queries().items() if t in STATS}
            stats = server.run(Path(__file__).with_name("first_file_probe.py"),
                               {"requests": [], "queries": queries})["rows"]
        observed.update({t: stats[t] for t in STATS})
    return polls


class State:
    def __init__(self, api, root, db, seed):
        self.rows, self.other, self.keys = sql.stopped(api, root, db)
        self.history, self.template = deepcopy(seed.history), seed.template
        self.files, self.symbols = {}, dict(seed.symbols)
        require(not self.rows[sync.USERS] and not self.rows[sync.PEERS]
                and target(self.rows, "Branch", self.history.repo)[2:] == ["master", self.history.head],
                "还原后分支或同步记录异常")

    def init_stats(self):
        h = self.history
        sql.insert(self.rows, self.keys, "RepoSize", h.repo, h.size, h.head)
        sql.insert(self.rows, self.keys, "RepoFileCount", h.repo, len(h.entries))

    def apply(self, api, server, db, batch, report, result, *, initial_blocks=False):
        h = self.history
        observed = sync.fingerprint_rows(first.mysql_rows(db)) if db else report["rows"]
        sync.normalize(observed, result["issued"])
        previous = deepcopy(self.rows)
        if initial_blocks:
            # repo-op.c:1482–1483。首次成功写原始块就为当前空库建统计行，尚未发布新提交。
            self.init_stats()
        for step, case in zip(batch, report["cases"], strict=True):
            name = step["name"]
            if step.get("rpc", [None])[0] == "seafile_generate_repo_token":
                sql.insert(self.rows, self.keys, sync.USERS, step["capture"], h.repo, v1.OWNER)
            if step.get("writes"):
                record = report["http"][name]
                h.publish(step, record, target(observed, "RepoInfo", h.repo)[3])
                if len(h.commits) == 2 and not any(r[1] == h.repo for r in self.rows["RepoSize"]):
                    self.init_stats()
                self.rows = first.published(self.rows, h)
                result["writes"][name] = {"head": h.head, "parent": h.commits[-1]["parent_id"],
                                          "root": h.commits[-1]["root_id"], "ctime": h.commits[-1]["ctime"],
                                          "size": h.size, "count": len(h.entries)}
            if "http" in step:
                record = report["http"][name]
                h.check_view(record["head"], record["files"])
            if "inspect" in step:
                require(step["inspect"].keys() == {"branch"} and
                        target(observed, "Branch", h.repo)[2:] == ["master", h.head], "冻结 master 查询不符")
                case["inspect"] = api.digest({"branch": [["$head"]]})
                case["historical_match"] &= case["inspect"] == api.digest(step["history"]["sqlite"])
        require(report["captures"]["head"] == h.head, "批次末 master 与提交不符")
        result["stat_polls"][batch[-1]["name"]] = settle(server, db, observed, self.rows, previous)
        self.files = report["files"]
        self.symbols.update(report["captures"])

    def export(self, api, root, db, issued):
        rows, other, keys = sql.stopped(api, root, db)
        sync.normalize(sync.fingerprint_rows(rows), issued)
        require((rows, other, keys) == (self.rows, self.other, self.keys), "停服后业务行、主键或模式不符")
        h = self.history
        h.verify(root, self.template)
        return {"rows_sha256": api.digest(rows), "other_sha256": other, "counters_sha256": api.digest(keys),
                "storage": first.share.data.storage(api, root), "head": h.head, "size": h.size,
                "count": len(h.entries), "commits": len(h.commits), "objects": len(h.objects)}
