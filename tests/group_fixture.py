"""在同一后端上用独立副本重放 v2 和 v5 群组与组织操作。"""

from contextlib import closing
import hashlib
from pathlib import Path
import runpy
import secrets
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from uuid import UUID

HERE = Path(__file__).resolve().parent
cc = SimpleNamespace(**runpy.run_path(str(HERE / "ccnet_fixture.py")))
require = cc.require
cc.PATHS["orgmgr.db"] = "ccnet/OrgMgr/orgmgr.db"
GROUPS = "3d300ecc46e24007ae87c03ef1e85d1cb173651cf1bf89c04f2f8d2c63159aa2"
ORGS = "233ec4fa12100b1846cd89a816a1b8ef89ecaa450d90b42638e100066f48b4a8"
GROUP_METHODS = set("""
    create_group remove_group group_add_member group_remove_member group_set_admin group_unset_admin
    set_group_name quit_group get_groups list_all_departments get_all_groups get_ancestor_groups get_group
    get_group_members get_members_with_prefix check_group_staff remove_group_user is_group_user
    set_group_creator search_groups search_group_members get_top_groups get_child_groups
    get_descendants_groups get_groups_members
""".split())
ORG_METHODS = set("""
    create_org_group create_org remove_org get_all_orgs count_orgs get_org_by_url_prefix get_org_by_id
    add_org_user remove_org_user get_orgs_by_user get_org_emailusers add_org_group remove_org_group
    is_org_group get_org_id_by_group get_org_groups get_org_groups_by_user get_org_top_groups
    org_user_exists is_org_staff set_org_staff unset_org_staff set_org_name
""".split())
SHARE_METHODS = {"check_permission", "seafile_group_share_repo", "get_group_repos_by_user",
                 "seafile_get_shared_groups_by_repo", "seafile_remove_repo_group"}
CREATED = {"create-root-reuses-next-id": "parent", "create-child": "child",
           "create-system-group": "system_group"}
PHASES = ("steps", "after_restart", "after_c_handoff", "verify")
# 仅适配两个固定 SQLite 故障注入点。MySQL 临时实例的业务账户没有 DDL 权限。
TRIGGERS = {
    "organization-group-link-failure": (
        "CREATE TRIGGER fail_org_group BEFORE INSERT ON OrgGroup FOR EACH ROW "
        "SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='fixture';"
    ),
    "organization-removal-failure": (
        "DELIMITER //\nCREATE TRIGGER fail_org_delete BEFORE DELETE ON Organization FOR EACH ROW "
        "BEGIN IF OLD.org_id=1 THEN SIGNAL SQLSTATE '45000' SET MESSAGE_TEXT='fixture'; END IF; END//\n"
        "DELIMITER ;\n"
    ),
}


def profiles(part, rid, shares):
    require(str(UUID(rid)) == rid, "普通库 ID 无效")
    identity = cc.identity_cases({"groups": [1, 2, 3], "orgs": [1, 2]}, True)
    for step in identity:
        step["name"] = "v2-" + step["name"]
    if part == "groups":
        selected = cc.frozen("v5/groups.json", GROUPS)["profiles"]
        selected["read-only"]["steps"] += [s for s in identity if s["request"][0] in GROUP_METHODS]
        lifecycle = selected["lifecycle"]
        lifecycle["symbols"]["repo"] = rid
        for step in lifecycle["steps"]:
            if step["name"] in CREATED:
                step["capture"] = CREATED[step["name"]]
        # 原夹具用 SQLite 回滚后的下一个 ID 作为常数。后续请求改用同端实际返回的 ID。
        for key in CREATED.values():
            del lifecycle["symbols"][key]
        for phase in PHASES:
            if not shares:
                lifecycle[phase] = [s for s in lifecycle.get(phase, []) if s["request"][0] not in SHARE_METHODS]
        lifecycle["verify"] = [{"name": "removed-parent-after-c", "request": ["get_group", "$parent"]}]
        return selected
    require(part == "organizations" and not shares, "未知场景组")
    selected = cc.frozen("v5/organizations.json", ORGS)["profiles"]
    extra = [s for s in identity if s["request"][0] in ORG_METHODS]
    primary = selected["organization-and-members"]
    primary["steps"] = extra + primary["steps"]
    primary["after_c_handoff"].append({"name": "c-renames-org", "request": ["set_org_name", 3, "C takeover"]})
    primary["verify"] = [{"name": "org-name-after-c", "request": ["get_org_by_id", 3]}]
    # 锁定 C 在有效正整数上会中断连接。只对照有响应的参数边界与关联保留状态。
    primary["steps"].extend([
        {"name": "add-isolated-org-link", "request": ["add_org_group", 2, 3]},
        {"name": "check-isolated-org-link", "request": ["is_org_group", 3]},
        {"name": "reject-invalid-org-link", "request": ["remove_org_group", -1, 3]},
        {"name": "after-invalid-org-link", "request": ["is_org_group", 3]},
    ])
    return selected


def seed(api, root, backend):
    with TemporaryDirectory(prefix="groups-seed-") as tmp:
        original = Path(tmp)
        repos, snapshot, source = api.prepare(backend, original)
        with cc.sandbox(api, snapshot) as db:
            if db is not None:
                db.restore(snapshot)
            with api.CServer(original, db) as server:
                cc.connect(api, server)
                ids = server.run(HERE / "ccnet_probe.py", {
                    "pid": server.evidence["pid"], "seed": secrets.token_hex(16),
                })
                server.stop_and_export(root)
            require(ids == {"groups": [1, 2, 3], "orgs": [1, 2]}, "v5 需要新建的群组与组织基准")
            cc.seed_rows(root, db, {"seed": [
                {"sql": "UPDATE RepoOwner SET owner_id='owner@example.test' WHERE repo_id=?",
                 "params": [repos["plain"]]},
            ]})
            return repos["plain"], db.snapshot() if db is not None else None, server.evidence, source


def seed_profile(root, db, name, spec):
    for command in spec.get("seed", []):
        require(command.get("database") == "orgmgr.db", "预期组织库造数")
        if db is None:
            path = root / cc.PATHS["orgmgr.db"]
            with closing(sqlite3.connect(path.as_uri() + "?mode=rw", uri=True)) as conn:
                conn.execute(command["sql"])
                conn.commit()
        elif command["sql"].startswith("CREATE TRIGGER"):
            db._admin(("USE ccnet_db;\n" + TRIGGERS[name]).encode())
        else:
            db.query("USE ccnet_db;" + command["sql"])


def split(steps):
    batch = []
    for step in steps:
        batch.append(step)
        if "inspect" in step or "capture" in step:
            yield batch
            batch = []
    if batch:
        yield batch


def execute(api, db, server, steps, symbols, clock):
    cc.connect(api, server)
    api.docker("cp", HERE / "ccnet_probe.py", f"{server.container_id}:/tmp/ccnet_probe.py")
    cases = []
    for items in split(steps):
        batch = cc.substitute(items, symbols)
        queries = batch[-1].get("inspect", {})
        for query in queries.values():
            query.setdefault("params", [])
            if db is not None:
                query["sql"] = query["sql"].replace('"Group"', '`Group`')
        result = server.run(HERE / "group_probe.py", {
            "pid": server.evidence["pid"], "steps": batch,
            "clock": clock, "inspect": queries if db is None else {},
        })
        require(len(result["cases"]) == len(batch), "漏执行请求")
        clock.update(result["clock"])
        symbols.update(result["captured"])
        observed = result["inspect"] if db is None else cc.mysql_inspect(api, db, queries)
        require(set(queries) == set(observed), "持久化断言缺失")
        cases.extend(result["cases"])
        if observed:
            cases[-1]["inspect"] = observed
    return cases


def run_profile(api, original, db, snapshot, expected, factory, name, spec):
    with TemporaryDirectory(prefix="ccnet-profile-") as tmp:
        base = Path(tmp)
        if db is not None:
            db.restore(snapshot)
            if name == "read-only":
                # DISTINCT 未指定排序。副本各自完成统计再启动服务，仍逐字比较原始顺序。
                status = db.query("USE ccnet_db;ANALYZE TABLE GroupUser")
                require(status.endswith("\tstatus\tOK"), "群组成员表统计未就绪")
        current = base / "input"
        shutil.copytree(original, current)
        seed_profile(current, db, name, spec)
        storage = api.storage_manifest(current)
        tables = (hashlib.sha256(db.snapshot()).hexdigest() if db is not None else
                  {str(p.relative_to(current)): api.file_sha256(p) for p in current.rglob("*.db")})
        cases, processes = [], []
        clock, symbols = {}, spec.get("symbols", {}).copy()
        for i, phase in enumerate(PHASES):
            steps = spec.get(phase, [])
            if not steps:
                continue
            use_c = factory is None or i >= 2
            process = api.CServer if use_c else factory
            after = base / phase
            after.mkdir()
            with process(current, db) as server:
                ev = server.evidence
                require(all(ev[k] == expected[k] for k in ("image", "config", "backend")), "服务环境不符")
                require((ev["sha256"] == expected["sha256"]) == use_c, "服务端身份不符")
                processes.append({k: ev[k] for k in ("pid", "container", "sha256")})
                batch = execute(api, db, server, steps, symbols, clock)
                for case in batch:
                    case["phase"] = phase
                cases.extend(batch)
                server.stop_and_export(after)
            require(api.storage_manifest(after) == storage, "身份变更不应改变对象")
            current = after
        candidates = [p["sha256"] for p in processes if p["sha256"] != expected["sha256"]]
        require(len(set(candidates)) <= 1, "候选进程发生变化")
        return {
            "cases": cases, "processes": processes, "input_sha256": api.digest([tables, storage]),
            "group_ids": {k: symbols[k] for k in CREATED.values() if k in symbols and name == "lifecycle"},
            **({"mysql_uuid": db.query("SELECT @@server_uuid")} if db is not None else {}),
        }


def assess(api, results, expected, name):
    digest = cc.compare(api, results, expected)
    first = results[0]
    require(all(r["group_ids"] == first["group_ids"] for r in results), "新建 ID 不符")
    by_name = {s["name"]: s for s in first["cases"]}
    if name == "lifecycle":
        require(len(set(first["group_ids"].values())) == 3, "新建群组 ID 缺失或重复")
        rollback = by_name["create-with-missing-parent-rolls-back"]["inspect"]
        require(rollback == dict.fromkeys(("groups", "members", "structure"), api.digest([])),
                "父部门不存在时未回滚")
        removed = by_name["remove-child"]["inspect"]
        require(all(removed[field] == api.digest([]) for field in ("group", "members", "structure")),
                "子部门未移除")
    if name in TRIGGERS:
        check_injected_failure(api, name, first["cases"])
    return {
        "sha256": digest, "calls": len(first["cases"]), "cases": first["cases"],
        "instances": [{k: v for k, v in r.items() if k != "cases"} for r in results],
    }


def check_injected_failure(api, name, cases):
    """除了两份 C 一致，还要看到失败点之前的写入，且重启后状态不变。"""
    if name == "organization-group-link-failure":
        state = {"links": [], "groups": [[4, -1]], "paths": [[4, "4"]]}
    else:
        state = {"organizations": [[1], [2]], "members": [[2, "owner@example.test", 1]],
                 "links": [[2, 3]], "groups": [], "accounts": []}
    expected = {field: api.digest(rows) for field, rows in state.items()}
    require([step.get("inspect") for step in cases] == [expected, expected],
            "组织故障注入或重启后的部分写入不符")


def run(api, backend, candidate=None, *, part="groups", shares=False):
    require(backend in ("sqlite", "mysql"), "未知数据库后端")
    with TemporaryDirectory(prefix="ccnet-groups-") as tmp:
        root = Path(tmp)
        rid, snapshot, expected, source = seed(api, root, backend)
        selected = profiles(part, rid, shares)
        first = {name: [] for name in selected}
        copies = [None, None] if candidate is None else [None, None, candidate]
        for factory in copies:
            with cc.sandbox(api, snapshot) as db:
                for name, spec in selected.items():
                    first[name].append(run_profile(api, root, db, snapshot, expected, factory, name, spec))
        results = {name: assess(api, rows, expected, name) for name, rows in first.items()}
        if candidate is not None:
            programs = {p["sha256"] for rows in first.values() for p in rows[-1]["processes"]
                        if p["sha256"] != expected["sha256"]}
            require(len(programs) == 1, "不同场景的候选服务产物不一致")
        methods = {s["method"] for profile in results.values() for s in profile["cases"]
                   if s["phase"] in ("steps", "after_restart")}
        required = GROUP_METHODS if part == "groups" else ORG_METHODS
        require(methods == required | (SHARE_METHODS if shares else set()), "接管前方法清单不全")
        return {
            "part": part, "backend": backend, "shares": shares, "candidate_checked": candidate is not None,
            "calls": sum(item["calls"] for item in results.values()), "methods": sorted(methods),
            "profiles": results, "c_revision": api.REVISION, "client": expected["client"],
            **({"mysql_version": source["mysql_version"]} if snapshot is not None else {}),
        }
