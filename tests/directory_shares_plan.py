"""保留 v6 原调用次序、原文、客户端解码和 SQL 断言，另补充失败和接管。"""

from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
fx = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_fixture.py")))
cc, share, require, PHASES = fx.cc, fx.share, fx.require, fx.PHASES
V6 = ("34305b5432375507a7c70c73808ff2f0476d39f69536ab30f380935070f7bb8c",
      "ea41d8545873cd826ac3b4485cc769f5dcebac820a900f713620d35e2cd26753")
PRIVATE = "2526f1ca-635b-4eb4-baf3-0db7fc20ff77"
MISSING = "b95bb53f-fe08-469f-b060-50cc4ca4bbd1"
USER, GROUP = "share_subdir_to_user", "share_subdir_to_group"
SET_USER, SET_GROUP = "update_share_subdir_perm_for_user", "update_share_subdir_perm_for_group"
DEL_USER, DEL_GROUP = "unshare_subdir_for_user", "unshare_subdir_for_group"
WRITES = (USER, GROUP, SET_USER, SET_GROUP, DEL_USER, DEL_GROUP)
PATH_USER, PATH_GROUP = "get_shared_repo_by_path", "get_group_shared_repo_by_path"
PERM, POP = "check_permission", ["pop_event", "seaf_server.event"]
REJECT, LOCKED, MAX_GROUP = "reject@example.test", "locked@example.test", 2147483647
ORIGIN, TEAM, OWNER, READER = "$origin", "/team", "$owner", "$reader"
VIEW, NESTED = "$virtual", "$nested"
U = [ORIGIN, TEAM, OWNER, READER]
G = [ORIGIN, TEAM, OWNER, "$group"]
F = [PRIVATE, "/fault", OWNER]
step = fx.step


def reject(name, request, message, code=503):
    item = step(name, request, None if request[0] in (USER, GROUP) else -1)
    item["raw"].update(err_code=code, err_msg=message)
    item["python"] = {"error": message}
    return item


def boundaries():
    for method in WRITES:
        personal = method in (USER, SET_USER, DEL_USER)
        adding = method in (USER, GROUP)
        args = [method, *(U if personal else G)]
        if method not in (DEL_USER, DEL_GROUP):
            args.append("rw")
        if adding:
            args.append("")
        invalid = [(1, "bad", "repo_id"), (2, "/", "path"), (3, "", "owner"),
                   (4, None if personal else -1, "share_user" if personal else "share_group")]
        if len(args) >= 6:
            invalid.append((5, "RW" if adding else None, "permission"))
        for index, bad, field in invalid:
            yield reject(f"{method}-bad-{field}", [*args[:index], bad, *args[index+1:]],
                         f"Invalid {field} parameter")
        if personal:
            message = "Can't share subdir to myself" if adding else "Invalid share_user parameter"
            yield reject(method + "-self", [*args[:4], OWNER, *args[5:]], message)
    yield reject("missing-source", [USER, MISSING, TEAM, OWNER, READER, "r", ""], "Origin library not exists", 500)
    yield reject("missing-directory", [GROUP, ORIGIN, "/absent", OWNER, 2, "r", ""], "Bad path")
    yield reject("normalized-root", [GROUP, ORIGIN, "//", OWNER, 2, "r", ""], "Invalid path", 500)
    yield reject("null-priority", [USER, None, None, None, None, None, None], "Invalid repo_id parameter")
    yield reject("empty-path", [GROUP, ORIGIN, "", "", -1, "", ""], "Invalid path parameter")


def extra(backend):
    mixed, owner = "MiXeD@Example.Test", share.OWNER.upper()
    fault = [*F, LOCKED]
    zero = [PRIVATE, "fault/group/", owner, 0]
    high = [*F, MAX_GROUP]
    return [
        step("duplicate-user", [USER, ORIGIN, "team///", OWNER, share.READER.upper(), "r", ""], VIEW),
        reject("duplicate-group", [GROUP, *G, "rw", ""], "Failed to share subdir to group", 500),
        lookup("unchanged-user", PATH_USER, "rw"),
        lookup("unchanged-group", PATH_GROUP, "r"),
        step("ignore-foreign-owner", [SET_GROUP, ORIGIN, TEAM, READER, 2, "rw"]),
        step("ignore-foreign-user", [DEL_USER, ORIGIN, TEAM, READER, OWNER]),
        step("no-user-match", [SET_USER, ORIGIN, "/sibling", OWNER, READER, "rw"]),
        step("no-group-match", [DEL_GROUP, ORIGIN, "/sibling", OWNER, 2]),
        step("share-from-virtual", [USER, VIEW, "nested/", owner, mixed, "r", ""], NESTED),
        step("nested-granted", [PERM, NESTED, mixed.lower()], "r"),
        step("nested-relative-update", [SET_USER, VIEW, "/nested", OWNER, mixed, "rw"]),
        step("nested-unchanged", [PERM, NESTED, mixed.lower()], "r"),
        step("nested-real-update", [SET_USER, ORIGIN, "team/nested/", owner, mixed, "rw"]),
        step("nested-changed", [PERM, NESTED, mixed.lower()], "rw"),
        step("mixed-revoke", [DEL_USER, ORIGIN, "/team/nested", owner, mixed]),
        step("case-difference", [PERM, NESTED, mixed.lower()], None if backend == "mysql" else "rw"),
        step("lower-revoke", [DEL_USER, ORIGIN, "/team/nested", OWNER, mixed.lower()]),
        step("mixed-removed", [PERM, NESTED, mixed.lower()], None),
        step("nested-group-reuse", [GROUP, VIEW, "/nested", OWNER, 0, "rw", ""], NESTED),
        step("no-relative-delete", [DEL_GROUP, VIEW, "nested/", OWNER, 0]),
        step("real-group-delete", [DEL_GROUP, ORIGIN, "/team/nested/", OWNER, 0]),
        *boundaries(),
        # 首次分享被拒绝时，原版已提交虚拟库。保留它，下一步及重启后均必须复用。
        {**reject("reject-user-insert", [USER, *F, REJECT, "r", ""],
                  "Failed to share subdir to user", 500), "residual": "failed"},
        step("unshared-after-failure", [PERM, "$failed", REJECT], None),
        reject("reject-group-insert", [GROUP, *F, 900, "r", ""], "Failed to share subdir to group", 500),
        step("reuse-after-failure", [USER, *fault, "r", ""], "$failed"),
        {**step("group-creates-view", [GROUP, *zero, "rw", None], "$zero"), "capture": "zero"},
        step("group-case-update", [SET_GROUP, PRIVATE, "/fault/group", OWNER, 0, "r"]),
        step("group-case-remove", [DEL_GROUP, PRIVATE, "/fault/group", OWNER, 0]),
        step("group-exact-remove", [DEL_GROUP, *zero]),
        step("self-different-case", [USER, PRIVATE, "/fault/group", OWNER, owner, "r", ""], "$zero"),
        step("owner-priority", [PERM, "$zero", OWNER], "rw"),
        step("self-case-update", [SET_USER, PRIVATE, "/fault/group", owner, OWNER, "rw"]),
        step("high-group", [GROUP, *high, "r", ""], "$failed"),
        reject("reject-user-update", [SET_USER, *fault, "rw"], "Failed to update share subdir permission for user", 500),
        reject("reject-group-update", [SET_GROUP, *high, "rw"], "Failed to update share subdir permission for group", 500),
        reject("reject-user-delete", [DEL_USER, *fault], "Failed to unshare subdir for user", 500),
        reject("reject-group-delete", [DEL_GROUP, *high], "Failed to unshare subdir for group", 500),
        step("user-survives", [PERM, "$failed", LOCKED], "r"),
        step("no-share-events", POP, None),
    ]


def lookup(label, method, permission):
    recipient = READER if method == PATH_USER else "$group"
    return {**step(label, [method, ORIGIN, TEAM, recipient, 0], None), "lookup": permission}


def plan_for(backend):
    profile = "user-and-group-share"
    plan = cc.frozen("v6/directory-shares.json", V6[0])["profiles"][profile]
    answers = cc.frozen("v6/directory-shares.expected.json", V6[1])[profile]
    require(plan["snapshot"] == "permissions" and plan["management"] and plan["share_writes"], "目录分享输入不符")
    for phase in ("c_setup", *PHASES[:3]):
        for item, ans in zip(plan[phase], answers[phase], strict=True):
            require(item["name"] == ans["name"], "v6 目录分享步骤缺失")
            item.update(frozen=True, raw=ans["raw"], python=ans["python"], rows=ans.get("sqlite", {}))
    # 在另一个普通库造数，避免改变冻结场景原库的目录、分支和映射数量。
    plan["c_setup"].append(step("C-prepares-faults", ["seafile_mkdir_with_parents", PRIVATE, "/", "fault/group", OWNER]))
    plan["steps"].extend(extra(backend))
    plan["after_restart"].extend([
        step("absent-user", [PATH_USER, ORIGIN, TEAM, READER, 0], None),
        step("absent-group", [PATH_GROUP, ORIGIN, TEAM, 2, 0], None),
        step("retry-user-insert", [USER, *F, REJECT, "rw", ""], "$failed"),
        step("retry-group-insert", [GROUP, *F, 900, "r", ""], "$failed"),
        step("retry-user-update", [SET_USER, *F, LOCKED, "rw"]),
        step("retry-group-update", [SET_GROUP, *F, MAX_GROUP, "rw"]),
        step("retry-user-permission", [PERM, "$failed", LOCKED], "rw"),
        step("retry-user-delete", [DEL_USER, *F, LOCKED]),
        step("retry-group-delete", [DEL_GROUP, *F, MAX_GROUP]),
        step("retry-removed", [PERM, "$failed", LOCKED], None),
    ])
    plan["after_c_handoff"].extend([
        step("C-sees-retry", [PERM, "$failed", REJECT], "rw"),
        step("C-reuses-view", [GROUP, *G, "rw", ""], VIEW),
        step("C-regrants-user", [USER, *U, "r", ""], VIEW),
        step("C-inherited", [PERM, NESTED, "$member"], "rw"),
        step("C-updates-user", [SET_USER, *U, "rw"]),
        step("C-updates-group", [SET_GROUP, *G, "r"]),
        {**step("C-adds-sibling", [GROUP, ORIGIN, "/sibling", OWNER, 2, "rw", ""], "$sibling"), "capture": "sibling"},
        step("C-sibling-permission", [PERM, "$sibling", "$member"], "rw"),
    ])
    plan["verify"] = [
        lookup("verify-user", PATH_USER, "rw"), lookup("verify-group", PATH_GROUP, "r"),
        step("verify-personal-priority", [PERM, VIEW, READER], "rw"),
        step("verify-inherited", [PERM, NESTED, "$member"], "r"),
        step("verify-sibling", [PERM, "$sibling", "$member"], "rw"),
        step("verify-retry", [PERM, "$failed", REJECT], "rw"),
        step("verify-origin-private", [PERM, ORIGIN, READER], None),
    ]
    return plan
