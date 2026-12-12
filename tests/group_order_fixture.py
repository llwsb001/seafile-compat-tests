"""原版、候选共用同一份群组基准。保留 SQLite 统计和索引对 DISTINCT 顺序的影响。"""

from contextlib import closing
from itertools import permutations
import json
from pathlib import Path
import runpy
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
groups = SimpleNamespace(**runpy.run_path(str(HERE / "group_fixture.py")))
require = groups.require
SIZES = (1, 2, 3, 4, 5, 8, 15, 16, 17, 31, 32, 33, 64, 256, 512, 1024, 8192, 9215, 9216,
         9217, 16384, 32766, 32767, 65535, 65536)
OWNER = "owner@example.test"
MEMBER = "d'angelo@example.test"


def batch_steps():
    def step(name, ids):
        return {"name": name, "request": ["get_groups_members", json.dumps(ids, separators=(",", ":"))]}

    steps = [step(f"ids-{n}", list(range(1, n + 1))) for n in SIZES]
    for n in (9215, 9216, 32767, 65536):
        steps.extend((
            step(f"descending-{n}", list(range(n, 0, -1))),
            step(f"repeat-{n}", ([2, 1, 2] * (n // 3 + 1))[:n]),
            step(f"sparse-{n}", [2, 1] + [i * 7 for i in range(2, n)]),
        ))
    return steps


def member_profile():
    def request(name, *args):
        return {"name": name, "request": list(args)}

    def inspect(name, *args):
        return {**request(name, *args), "inspect": {"member": {
            "database": "groupmgr.db", "params": [3, MEMBER],
            "sql": "SELECT user_name FROM GroupUser WHERE group_id=? AND user_name=?",
        }}}

    return {
        "steps": [
            inspect("insert-name", "group_add_member", 3, OWNER, MEMBER),
            request("name-accepted", "is_group_user", 3, MEMBER, 0),
            request("member-search", "search_group_members", 3, "d'angelo"),
            request("prefix-nothing", "get_members_with_prefix", 3, "zz"),
            request("prefix-d", "get_members_with_prefix", 3, "d"),
            request("prefix-full-name", "get_members_with_prefix", 3, "d'angelo"),
            request("prefix-pair", "get_members_with_prefix", 3, "d''angelo"),
            request("prefix-no-match", "get_members_with_prefix", 3, "d'artagnan"),
            request("list-negative-start", "get_all_groups", -1, 1, None),
            request("search-negative-start", "search_groups", "e", -1, 1),
            request("list-negative-limit", "get_group_members", 2, 0, -2),
            request("list-wide", "get_group_members", 2, 0, 2147483647),
            request("list-old", "get_group_members", 2, 0, -1),
        ],
        "after_restart": [inspect("name-restart", "is_group_user", 3, MEMBER, 0)],
        "after_c_handoff": [
            inspect("c-reads-name", "is_group_user", 3, MEMBER, 0),
            inspect("c-removes-name", "group_remove_member", 3, OWNER, MEMBER),
        ],
        "verify": [inspect("absent-after-c", "is_group_user", 3, MEMBER, 0)],
    }


def analyze(root, extra_index):
    path = root / groups.cc.PATHS["groupmgr.db"]
    with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as conn:
        if extra_index:
            conn.execute("CREATE INDEX custom_group_member ON GroupUser(user_name DESC, group_id)")
        conn.execute("ANALYZE GroupUser")
        rows = dict(conn.execute("SELECT idx, stat FROM sqlite_stat1 WHERE tbl='GroupUser'"))
        require(rows.get("groupid_username_indx") == "5 2 1" and rows.get("username_indx") == "5 2",
                "群组成员统计未就绪")
        require(("custom_group_member" in rows) == extra_index, "额外索引与场景不符")
        conn.commit()
    return rows


def check_members(api, cases):
    by_name = {s["name"]: s for s in cases}
    for name in ("insert-name", "name-restart", "c-reads-name", "c-removes-name", "absent-after-c"):
        present = name in ("insert-name", "name-restart", "c-reads-name")
        require(by_name[name]["inspect"]["member"] == api.digest([[MEMBER]] if present else []),
                f"{name} 的成员行不符")
    for name in ("name-accepted", "name-restart", "c-reads-name", "absent-after-c"):
        require(by_name[name]["decoded"] == api.digest({"ret": int(name != "absent-after-c")}),
                f"{name} 的成员状态不符")
    for name in ("insert-name", "c-removes-name"):
        require(by_name[name]["decoded"] == api.digest({"ret": 0}), f"{name} 写入结果不符")
    for name in ("prefix-nothing", "prefix-full-name", "prefix-no-match"):
        require(by_name[name]["raw"] == api.digest({"ret": None})
                and by_name[name]["decoded"] == api.digest({"ret": []}), "空前缀结果与原版不符")
    match = api.digest({"ret": [{"group_id": 3, "user_name": MEMBER, "is_staff": 0}]})
    require(by_name["prefix-d"]["raw"] == by_name["prefix-pair"]["raw"]
            and by_name["prefix-d"]["decoded"] == by_name["prefix-pair"]["decoded"] == match,
            "成员姓名未匹配")


def check_batches(api, cases):
    def digest(names):
        return api.digest({"ret": [
            {"group_id": 0, "user_name": f"{name}@example.test", "is_staff": 0} for name in names
        ]})

    # 此处只检查成员集合和去重。每份副本的实际顺序已经由 cc.compare 逐字比较。
    all_members = {digest(names) for names in permutations(("owner", "member", "reader"))}
    for item in cases:
        valid = {digest(("owner",))} if item["name"] == "ids-1" else all_members
        require(item["decoded"] in valid, f"{item['name']} 的成员缺少或重复")


def run(api, backend, candidate=None):
    require(backend in ("sqlite", "mysql"), "未知数据库后端")
    with TemporaryDirectory(prefix="group-order-") as tmp:
        base = Path(tmp)
        root = base / "original"
        root.mkdir()
        _, snapshot, expected, source = groups.seed(api, root, backend)
        batch = {"steps": batch_steps()}
        profiles = {"read-only": (root, batch), "members": (root, member_profile())}
        stats = {}
        if backend == "sqlite":
            for name in ("analyzed", "extra-index"):
                copy = base / name
                shutil.copytree(root, copy)
                stats[name] = analyze(copy, name == "extra-index")
                profiles[name] = (copy, batch)
        results = {name: [] for name in profiles}
        factories = [None, None] if candidate is None else [None, None, candidate]
        for factory in factories:
            with groups.cc.sandbox(api, snapshot) as db:
                for name, (path, spec) in profiles.items():
                    result = groups.run_profile(api, path, db, snapshot, expected, factory, name, spec)
                    results[name].append(result)

        reports = {}
        for name, rows in results.items():
            digest = groups.cc.compare(api, rows, expected)
            cases = rows[0]["cases"]
            spec = profiles[name][1]
            require([(s["phase"], s["name"], s["request"]) for s in cases] ==
                    [(phase, step["name"], api.digest(step["request"]))
                     for phase in groups.PHASES for step in spec.get(phase, [])], "请求内容或重启阶段不符")
            if name == "members":
                check_members(api, cases)
            else:
                check_batches(api, cases)
            reports[name] = {"sha256": digest, "cases": cases,
                             "instances": [{k: v for k, v in row.items() if k != "cases"} for row in rows]}
        if candidate is not None:
            require(len({rows[2]["processes"][0]["sha256"] for rows in results.values()}) == 1,
                    "各场景的候选程序不同")
        return {"backend": backend, "candidate_checked": candidate is not None,
                "client": expected["client"], "c_revision": api.REVISION, "statistics": stats,
                "calls": sum(len(p["cases"]) for p in reports.values()), "profiles": reports,
                **({"mysql_version": source["mysql_version"]} if snapshot is not None else {})}
