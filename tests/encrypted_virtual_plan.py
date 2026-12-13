"""以 v5 冻结加密库为来源。库 ID、口令及文件 ID 占位符只在运行时展开。"""

from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
lib = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_library_fixture.py")))
shares = SimpleNamespace(**runpy.run_path(str(HERE / "directory_shares_rows.py")))
base, p, d = lib.base, lib.p, shares.plan
require, step, failure = base.require, p.step, base.failure
OWNER, READER, MEMBER = p.OWNER, p.OTHER, "member@example.test"
CREATE, POST_DIR, STATUS = base.CREATE, "seafile_post_dir", "set_repo_status"
TEAM, NESTED = "/team", "/team/nested"
PAYLOAD, NEXT = "payload.txt", "next.txt"
VIEWS = {"magic2": "v2", "magic3": "v3", "magic4": "v4", "pbkdf": "v2-pbkdf2",
         "argon": "v4-argon2id", "nested": "v2", "control": "plain"}
ORIGINS = tuple(dict.fromkeys(VIEWS.values()))
WRITES = {CREATE, p.POST, POST_DIR, STATUS, *d.WRITES}


def post(alias, parent, leaf):
    return [p.POST, "$" + alias, base.v1.INPUT, parent, leaf, OWNER]


def setup():
    items = [step("prepare-" + alias, [POST_DIR, "$" + alias, "/", "team", OWNER], write=alias)
             for alias in ORIGINS]
    items += [step("prepare-nested", [POST_DIR, "$v2", TEAM, "nested", OWNER], write="v2"),
              *p.unlock("source", "v4-argon2id", "$password"),
              step("seed-payload", post("v4-argon2id", TEAM, PAYLOAD), write="v4-argon2id")]
    return items


def create(source, password, path=TEAM):
    return [CREATE, "$" + source, path, "view " + source, "desc " + source, READER, password]


def permission(label, view, user, expected):
    return step(label, [d.PERM, "$" + view, user], expected)


def build_views():
    version = "Library encryption version must be higher than 2"
    required, wrong = "Password is not set", "Incorrect password"
    user = [d.USER, "$v2-pbkdf2", TEAM, OWNER, READER, "rw"]
    group = [d.GROUP, "$v4-argon2id", TEAM, OWNER, 2, "r"]
    return [
        failure("root-first", create("v1", None, "/"), "Invalid path", 500),
        failure("v1-before-missing", create("v1", None), version),
        failure("v1-before-path", create("v1", "$password"), version),
        failure("null-password", create("v2", None), required),
        failure("empty-password", create("v3", ""), required),
        failure("wrong-before-path", create("v4", "$wrong", "/missing"), wrong, 500),
        failure("correct-missing", create("v4", "$password", "/missing"), "Bad path"),
        failure("file-as-directory", create("v4", "$password", "/sealed.txt"), "Bad path"),
        failure("user-null", [*user, None], required),
        failure("user-wrong", [*user, "$wrong"], wrong, 500),
        failure("group-empty", [*group, ""], required),
        failure("group-wrong", [*group, "$wrong"], wrong, 500),
        step("read-only", [STATUS, "$v2", 1]),
        failure("status-before-password", create("v2", None), "Unnormal repo status", 500),
        step("restore-writable", [STATUS, "$v2", 0]),
        step("magic2-create", create("v2", "$password", "team///"), "$magic2", capture="magic2"),
        step("lock-existing", [STATUS, "$v2", 1]),
        step("reuse-before-status", create("v2", None), "$magic2"),
        step("unlock-existing", [STATUS, "$v2", 0]),
        step("reuse-before-password", create("v2", "$wrong"), "$magic2"),
        failure("nested-needs-password", create("magic2", None, "nested/"), required),
        failure("nested-wrong", create("magic2", "$wrong", "nested/"), wrong, 500),
        step("nested-create", create("magic2", "$password", "nested/"), "$nested", capture="nested"),
        step("reuse-nested", create("v2", None, NESTED), "$nested"),
        step("magic3-create", create("v3", "$password"), "$magic3", capture="magic3"),
        step("magic4-create", create("v4", "$password"), "$magic4", capture="magic4"),
        step("user-creates", [*user, "$password"], "$pbkdf", capture="pbkdf"),
        step("group-creates", [*group, "$password"], "$argon", capture="argon"),
        step("plain-with-password", create("plain", "$password"), "$control", capture="control"),
        step("share-reuse", [d.USER, "$v4-argon2id", "team/", OWNER, READER, "rw", "$wrong"], "$argon"),
        permission("reuse-grants", "argon", READER, "rw"),
        step("revoke-reuse", [d.DEL_USER, "$v4-argon2id", TEAM, OWNER, READER]),
        step("share-nested-reuse", [d.USER, "$magic2", "nested", OWNER, READER, "r", None], "$nested"),
    ]


def checks(phase):
    items = [
        step("same-nested", create("magic2", None, "/nested/"), "$nested"),
        step("reuse-hash", create("v2-pbkdf2", "$wrong"), "$pbkdf"),
        step("origin-owner", ["seafile_get_repo_owner", "$magic2"], OWNER),
        permission("existing-owner", "magic2", OWNER, "rw"),
        permission("creator-not-owner", "magic2", READER, None),
        permission("nested-only", "nested", READER, "r"),
        permission("shared-user", "pbkdf", READER, "rw"),
        permission("shared-group", "argon", MEMBER, "r"),
        # 冻结组 2 同时包含 reader 和 member，撤销个人写权限后仍有组读权限。
        permission("revoked-user-keeps-group", "argon", READER, "r"),
        permission("unshared-user", "argon", "outsider@example.test", None),
        permission("private-user", "v2-pbkdf2", READER, None),
        permission("private-group", "v4-argon2id", MEMBER, None),
        step("view-lookup", [base.first.LOOKUP, "$argon", "/" + PAYLOAD], "$file"),
        step("view-blocks", ["seafile_list_file_blocks", "$argon", "$file", 0, -1], "$blocks"),
        step("origin-lookup", [base.first.LOOKUP, "$v4-argon2id", TEAM + "/" + PAYLOAD], "$file"),
        step("view-size", ["seafile_server_repo_size", "$argon"], 138 if phase == "verify" else 69),
        step("no-event", p.POP, None),
    ]
    for view in VIEWS:
        items.append(p.view(view + "-repo", view))
        if view == "control":
            continue
        items += p.cold(view)
        if phase in ("steps", "after_c_handoff"):
            items += [
                p.error(view + "-reject", [p.SET, "$" + view, OWNER, "$wrong"], "Incorrect password", 500),
                *p.unlock(view, view, "$password"),
                step(view + "-reader-cold", [p.IS_SET, "$" + view, READER]),
            ]
        elif view == "argon":
            items += p.unlock(view, view, "$password")
    for source in ORIGINS:
        if source != "plain":
            items.append(step("separate-" + source, [p.IS_SET, "$" + source, OWNER]))
            if phase in ("steps", "after_c_handoff"):
                items += p.unlock(source, source, "$password")
    if phase == "after_c_handoff":
        items += [step("continue-writing", post("argon", "/", NEXT), write="argon"),
                  step("origin-event", p.POP, "$event"), step("no-extra-event", p.POP, None)]
    if phase in ("after_c_handoff", "verify"):
        items += [step("new-lookup", [base.first.LOOKUP, "$argon", "/" + NEXT], "$file"),
                  step("merged-lookup", [base.first.LOOKUP, "$v4-argon2id", TEAM + "/" + NEXT], "$file"),
                  step("final-size", ["seafile_server_repo_size", "$argon"], 138)]
    return items


def plan():
    return {"c_setup": setup(), **{phase: (build_views() if phase == "steps" else []) + checks(phase)
                                  for phase in base.PHASES}}
