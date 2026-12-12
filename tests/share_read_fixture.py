"""在独立 v2 副本逐端对照 v5 分享、组织查询、子目录撤权及 C 接管。"""

from contextlib import closing
from pathlib import Path
import runpy
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
data = SimpleNamespace(**runpy.run_path(str(HERE / "permission_data.py")))
cc = SimpleNamespace(**runpy.run_path(str(HERE / "ccnet_fixture.py")))
cc.PATHS["orgmgr.db"] = data.PATHS["orgmgr.db"]
require = data.require
REVISION = "6b13248efe65bf743883998050197dd80839843b"
CLIENT = "/opt/c-src/python/seafile/rpcclient.py"
PHASES = ("steps", "after_restart", "after_c_handoff", "verify")
V5 = {
    "shares": ("47a9d4bcaeb7afeeb8a3ef699beddfc26f54c3b0dfe31236cc618f9877bc86ed",
               "d58ed11ffc2ef1c6ef3c2fc2306fe3d455d459428d61e825ca4af9c6bf1f932e", 73),
    "org-shares": ("718de86f95f8d9916a2bb4cc6e622e969467c5b3c553304e5d0e6d42084fe1ab",
                   "4ac66e1c9398df3b008da21ad8a0e1d6b43addef5c94a801fd7e3c95c76dd899", 47),
}
# SQLite 的原始 INSERT 没有列名，MySQL 的安装表另有自增主键。
SEED_COLUMNS = {
    "Organization": "org_id,org_name,url_prefix,creator,ctime",
    "OrgUser": "org_id,email,is_staff", "OrgGroup": "org_id,group_id",
    "GroupUser": "group_id,user_name,is_staff", "OrgRepo": "org_id,repo_id,user",
    "OrgSharedRepo": "org_id,repo_id,from_email,to_email,permission",
    "OrgGroupRepo": "org_id,repo_id,group_id,owner,permission",
}
USERS = "seafile_get_shared_users_for_subdir"
GROUPS = "seafile_get_shared_groups_for_subdir"
OWNER = "owner@example.test"
READER = "reader@example.test"
WRITER = "writer@example.test"
ORIGIN = "f2207773-8420-47d0-8f7c-dd8d7aeb1ea9"
DOCS = "daa1e795-8e28-439a-956c-ee6eb953ae57"
NEAR = "39462fe9-d263-4ed6-bf0d-99246e786d4d"
MYSQL_STATS = ("SharedRepo", "RepoGroup", "InnerPubRepo", "OrgSharedRepo", "OrgGroupRepo",
               "RepoOwner", "Branch", "RepoInfo", "RepoSize", "VirtualRepo", "ccnet_db.GroupUser")


def frozen_profiles(backend):
    require(backend in ("sqlite", "mysql"), "未知数据库后端")
    selected = {}
    for suite, (digest, responses, count) in V5.items():
        specs = cc.frozen(f"v5/{suite}.json", digest)["profiles"]
        original = cc.frozen(f"v5/{suite}.expected.json", responses)
        require(specs.keys() == original.keys(), "冻结场景不完整")
        total = 0
        for name, item in specs.items():
            require(item["snapshot"] == "permissions" and name not in selected, "重复或不支持的快照")
            symbols = item["symbols"]
            spec = {"seed": cc.substitute(item.get("seed", []), symbols), "symbols": symbols}
            for stmt in spec["seed"]:
                table = stmt["sql"].split()[2]
                stmt["sql"] = stmt["sql"].replace(" VALUES ", f" ({SEED_COLUMNS[table]}) VALUES ")
            for phase in PHASES[:3]:
                steps = []
                for source, expected in zip(item.get(phase, []), original[name].get(phase, []), strict=True):
                    require(source["name"] == expected["name"], "冻结步骤次序不符")
                    step = cc.substitute({k: v for k, v in source.items() if k != "go_expected"}, symbols)
                    if backend == "sqlite":
                        step.update(expect=expected["raw"], python=expected["python"])
                    if "inspect" in step:
                        step["rows"] = expected["sqlite"]
                    if step.get("raw_only"):
                        require(step["request"][0] == "set_org_group_repo_permission", "未知原始调用")
                        step["missing"] = True
                    steps.append(step)
                total += len(steps)
                spec[phase] = steps
            selected[name] = spec
        require(total == count, "冻结分享步骤缺失")
    return selected


def case(name, request, **checks):
    return {"name": name, "request": request, **checks}


def recipients(kind, repo, *pairs):
    key = "user" if kind == USERS else "group-id"
    return {"ret": [{"repo-id": repo, key: target, "perm": perm} for target, perm in pairs]}


def subdirs(backend):
    for kind, label in ((USERS, "users"), (GROUPS, "groups")):
        docs = (recipients(kind, DOCS, (WRITER, "r"), (READER, "r")) if kind == USERS
                else recipients(kind, DOCS, (1, "r")))
        near = recipients(kind, NEAR, (WRITER if kind == USERS else 1, "rw"))
        empty = {"ret": None}
        null = {"ret": None, "err_code": 503, "err_msg": "Argument should not be null"}
        bad = {"ret": None, "err_code": 503, "err_msg": "Invalid repo_id"}
        for name, repo, path, owner, expected in (
            ("docs", ORIGIN, "/docs", OWNER, docs),
            ("relative", ORIGIN, "docs/", OWNER, docs),
            ("nested", ORIGIN, "/docs/near", OWNER, near),
            ("no-share", ORIGIN, "/docs/near/deep", OWNER, empty),
            ("sibling", ORIGIN, "/docset", OWNER, empty),
            ("absent", ORIGIN, "/missing", OWNER, empty),
            ("root", ORIGIN, "/", OWNER, empty),
            ("virtual", DOCS, "/near", OWNER, empty),
            ("nonowner", ORIGIN, "/docs", READER, empty),
            ("case", ORIGIN, "/docs", OWNER.upper(), docs if backend == "mysql" else empty),
            ("invalid", "bad", "/docs", OWNER, bad),
            ("null-repo", None, "/docs", OWNER, null),
            ("null-path", ORIGIN, None, OWNER, null),
            ("null-owner", ORIGIN, "/docs", None, null),
        ):
            yield case(f"subdir-{label}-{name}", [kind, repo, path, owner], expect=expected)


def supplement(selected, backend):
    read = selected["default-read-only"]["steps"]
    read.extend(subdirs(backend))
    org = selected["two-organizations"]["steps"]
    for request in (
        ["seafile_list_org_share_repos", 31, OWNER, "from_email", -1, -1],
        ["get_org_group_repoids", 31, 1], ["get_org_group_repo_owner", 31, 1, DOCS],
        ["get_org_group_repos_by_owner", 31, OWNER], ["get_org_groups_by_repo", 31, DOCS],
        ["list_org_inner_pub_repos", 31], ["list_org_inner_pub_repos_by_owner", 31, OWNER],
    ):
        org.append(case("unregistered-" + request[0], request, missing=True))
    user = selected["personal"]
    user["steps"] += [
        case("remove-docs-reader", ["seafile_remove_share", DOCS, OWNER, READER]),
        case("remaining-docs-user", [USERS, ORIGIN, "/docs", OWNER],
             expect=recipients(USERS, DOCS, (WRITER, "r"))),
    ]
    group = selected["group"]
    group["steps"] += [
        case("add-docs-child", ["seafile_group_share_repo", DOCS, 2, OWNER, "rw"]),
        case("docs-group-order", [GROUPS, ORIGIN, "/docs", OWNER],
             expect=recipients(GROUPS, DOCS, (2, "rw"), (1, "r"))),
        case("remove-docs-parent", ["seafile_group_unshare_repo", DOCS, 1, OWNER]),
        case("remaining-docs-group", [GROUPS, ORIGIN, "/docs", OWNER],
             expect=recipients(GROUPS, DOCS, (2, "rw"))),
    ]
    for spec in (user, group):
        for phase in ("after_restart", "after_c_handoff"):
            last = spec["steps"][-1]
            spec[phase].append({**last, "name": f"{last['name']}-{phase}"})
    rid, guest = user["symbols"]["repo"], user["symbols"]["guest"]
    public = selected["public"]["symbols"]["personal"]
    for name, write, readback in (
        ("personal", ["set_share_permission", rid, OWNER, guest, "rw"],
         case("c-verified-user", ["get_shared_users_by_repo", rid], expect=recipients(USERS, rid, (guest, "rw")))),
        ("group", ["set_group_repo_permission", 2, rid, "r"],
         case("c-verified-group", ["seafile_list_repo_shared_group", OWNER.upper(), rid],
              expect=recipients(GROUPS, rid, (2, "r")))),
        ("public", ["set_inner_pub_repo", public, "rw"], case("c-verified-public", ["list_inner_pub_repos"], count=1)),
        ("organization-link-changes", ["add_org_group", 31, 2],
         case("c-verified-link", ["get_org_id_by_group", 2], expect={"ret": 31})),
    ):
        selected[name]["after_c_handoff"].append(case("c-continues-" + name, write))
        selected[name]["verify"] = [readback]


def write_check(request):
    """按刚改动的关系读取真实存储字段，保留大小写、空权限及撤权后的空行。"""
    method, *args = request
    if method in ("seafile_add_share", "set_share_permission", "seafile_remove_share"):
        rid, owner, recipient, *permission = args
        query = {"sql": "SELECT from_email, permission FROM SharedRepo WHERE repo_id=? AND to_email=?",
                 "params": [rid, recipient]}
        rows = [[owner.lower(), *permission]] if permission else []
    elif method in ("seafile_group_share_repo", "set_group_repo_permission", "seafile_group_unshare_repo"):
        if method == "set_group_repo_permission":
            group, rid, perm = args
            owner = OWNER.upper()
        else:
            rid, group, owner, *permissions = args
            perm = permissions[0] if permissions else None
        query = {"sql": "SELECT user_name, permission FROM RepoGroup WHERE repo_id=? AND group_id=?",
                 "params": [rid, group]}
        rows = [[owner, perm]] if perm is not None else []
    elif method in ("set_inner_pub_repo", "unset_inner_pub_repo"):
        query = {"sql": "SELECT permission FROM InnerPubRepo WHERE repo_id=?", "params": [args[0]]}
        rows = [args[1:]] if len(args) == 2 else []
    elif method == "add_org_group":
        query = {"database": "orgmgr.db", "sql": "SELECT org_id FROM OrgGroup WHERE group_id=?",
                 "params": [args[1]]}
        rows = [[args[0]]]
    else:
        return None
    return query, rows


def profiles(backend):
    selected = frozen_profiles(backend)
    supplement(selected, backend)
    # 两端各自实测。保留大小写差异和组织过滤的原版行为，列表顺序另做逐字对比。
    counts = {"uppercase-lookup-is-exact": 6 if backend == "mysql" else 0,
              "member-repos-and-ancestor": 6, "north-group-libraries": 4, "south-group-libraries": 4,
              "no-cross-organization-group-library": 2, "unknown-org-has-no-results": 4,
              "group-share-needs-an-organization-link": 1, "existing-membership-now-sees-share": 1}
    for spec in selected.values():
        for phase in PHASES:
            for step in spec.get(phase, []):
                if step["name"] in counts:
                    step["count"] = counts[step["name"]]
                if change := write_check(step["request"]):
                    step.setdefault("inspect", {})["changed"] = change[0]
                    step.setdefault("rows", {})["changed"] = change[1]
                    step.setdefault("expect", {"ret": 0})
                for query in step.get("inspect", {}).values():
                    query.setdefault("params", [])
                    if backend == "mysql":
                        query["sql"] = query["sql"].replace("ORDER BY rowid", "ORDER BY id")
    return selected


def execute(api, server, db, steps):
    cc.connect(api, server)
    api.docker("cp", HERE / "ccnet_probe.py", f"{server.container_id}:/tmp/ccnet_probe.py")
    cases = []
    for batch, queries in cc.batches(steps):
        result = server.run(HERE / "share_read_probe.py", {
            "pid": server.evidence["pid"], "steps": batch, "inspect": queries if db is None else {},
        })
        require([s["name"] for s in result["cases"]] == [s["name"] for s in batch], "回放步骤不符")
        cases.extend(result["cases"])
        if queries:
            observed = result["inspect"] if db is None else cc.mysql_inspect(api, db, queries)
            expected = {key: api.digest(rows) for key, rows in batch[-1]["rows"].items()}
            require(observed == expected, f"{batch[-1]['name']} 即时数据库行不符")
            cases[-1]["inspect"] = observed
    return cases


def database(api, root, db):
    if db is not None:
        return data.database(api, root, db)
    # SQLite 页布局不参与跨实现比较。保留每张表、索引及业务行的逻辑导出。
    digests = {}
    for name, path in data.PATHS.items():
        with closing(sqlite3.connect((root / path).as_uri() + "?mode=ro", uri=True)) as conn:
            digests[name] = api.digest(list(conn.iterdump()))
    return api.digest(digests)


def identify(api, server, backend, db, original, programs):
    ev = server.evidence
    binary = "/opt/c/bin/seaf-server" if original else "/tmp/seaf/seaf-server"
    revision = ev.get("revision" if original else "client_revision")
    require((backend == "mysql") == (db is not None) and ev["backend"] == backend
            and ev["client"] == CLIENT and revision == REVISION
            and ev["socket"] == "/tmp/seaf/seafile-data/seafile.sock" and ev["container"] == server.container_id,
            "进程、后端或客户端不符")
    require(ev["binary"] == binary, "进程路径不符")
    if original:
        require(programs.setdefault("c", ev["sha256"]) == ev["sha256"], "原版产物发生变化")
    else:
        require(programs["c"] != ev["sha256"], "候选复用原版产物")
        require(programs.setdefault("candidate", ev["sha256"]) == ev["sha256"], "候选产物发生变化")
    require(all(programs.setdefault(key, ev[key]) == ev[key] for key in ("config", "image"))
            and "use_go_fileserver=false" in ev["config"], "运行环境不同")
    network = "none" if db is None else "container:" + db.container_id
    require(api.docker("inspect", "--format", "{{.HostConfig.NetworkMode}}", server.container_id) == network,
            "服务网络与隔离数据库不符")
    return {k: ev[k] for k in ("container", "pid", "sha256")}


def run_profile(api, backend, root, db, spec, factory, programs):
    with TemporaryDirectory(prefix="share-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        cc.seed_rows(current, db, spec)
        if db is not None:
            # C 的多表查询没有完整排序条件。各副本在相同时间点更新统计，不重排返回列表。
            status = db.query("ANALYZE TABLE " + ", ".join(MYSQL_STATS)).splitlines()
            require(len(status) == len(MYSQL_STATS) and all(s.endswith("\tstatus\tOK") for s in status),
                    "MySQL 分享表统计未就绪")
        storage = data.storage(api, current)
        before = database(api, current, db)
        result = {"input_sha256": api.digest([before, storage]), "processes": [], "cases": [], "database": {}}
        if db is not None:
            result["mysql_uuid"] = db.query("SELECT @@server_uuid")
        for phase in PHASES:
            steps = spec.get(phase, [])
            if not steps:
                continue
            original = factory is None or phase in ("after_c_handoff", "verify")
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db, config_append="") as server:
                result["processes"].append(identify(api, server, backend, db, original, programs))
                cases = execute(api, server, db, steps)
                result["cases"].extend({**s, "phase": phase} for s in cases)
                server.stop_and_export(after)
            require(data.storage(api, after) == storage, "分享操作不应改变存储对象")
            state = database(api, after, db)
            changed = any("changed" in s.get("inspect", {}) for s in steps)
            require((state != before) == changed, f"{phase} 停服后的数据库变更不符")
            result["database"][phase] = state
            before, current = state, after
        return result


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == REVISION, "原版 C 版本不符")
    selected = profiles(backend)
    programs, runs = {}, {name: [] for name in selected}
    with TemporaryDirectory(prefix="share-reads-") as tmp:
        root = Path(tmp)
        snapshot, source = data.prepare(api, backend, root, "granted", sql_dir)
        for factory in ([None, None] if candidate is None else [None, None, candidate]):
            with cc.sandbox(api, snapshot) as db:
                if db is not None:
                    require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) ==
                            source["mysql_image"], "MySQL 镜像与建表实例不一致")
                for name, spec in selected.items():
                    if db is not None:
                        db.restore(snapshot)
                    runs[name].append(run_profile(api, backend, root, db, spec, factory, programs))
        reports = {}
        for name, copies in runs.items():
            digest = cc.compare(api, copies, {"backend": backend, "container": None})
            require(all(r["database"] == copies[0]["database"] for r in copies), f"{name} 停服后的数据库不同")
            reports[name] = {"sha256": digest, "cases": copies[0]["cases"],
                             "instances": [{k: v for k, v in r.items() if k != "cases"} for r in copies]}
        return {"backend": backend, "candidate_checked": candidate is not None,
                "c_revision": REVISION, "client": CLIENT, "source": source, "programs": programs,
                "profiles": reports, "storage": data.storage(api, root),
                "calls": sum(len(report["cases"]) for report in reports.values())}
