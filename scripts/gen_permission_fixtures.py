#!/usr/bin/env python3
"""Generate the SQLite permission fixtures using the pinned C server."""

import argparse
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import tarfile
from tempfile import TemporaryDirectory
import time

from compare_permissions import CompatClient, DATABASES, call_raw, redact, sha256

C_COMMIT = "fa46d4c43a9a23ff2f70acf92c14e6cb28955664"
SQL_SCRIPTS = {
    "seafile.db": "seafile.sql",
    "config.db": "config.sql",
    "usermgr.db": "user.sql",
    "groupmgr.db": "groupmgr.sql",
    "orgmgr.db": "org.sql",
}
CONFIG = """[general]
cloud_mode = {cloud}

[database]
type = sqlite
create_tables = true

[fileserver]
use_go_fileserver = true
"""
OWNER = "owner@example.test"
READER = "reader@example.test"
MEMBER = "member@example.test"
WRITER = "writer@example.test"
GUEST = "guest@example.test"
DISABLED = "disabled@example.test"
MISSING = "missing@example.test"
UNKNOWN_REPO = "00000000-0000-0000-0000-000000000000"
UNSPECIFIED = object()


def write_json(path: Path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def initialize(source: Path, root: Path):
    for name, relative in DATABASES.items():
        db_path = root / relative
        db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(db_path)) as db:
            db.executescript((source / "scripts/sql/sqlite" / SQL_SCRIPTS[name]).read_text())


@contextmanager
def c_server(prefix: Path, root: Path, *, profile: str = "standard", cloud: bool = False):
    data, ccnet = root / "data", root / "ccnet"
    (root / "seafile.conf").write_text(CONFIG.format(cloud=str(cloud).lower()))
    pipe = root / profile
    pipe.mkdir()
    socket = pipe / "seafile.sock"
    log = root / "server.log"
    env = {**os.environ, "JWT_PRIVATE_KEY": "fixture-only-key", "SEAFILE_LOG_TO_STDOUT": "true"}
    with log.open("w") as output, subprocess.Popen(
        [str(prefix / "bin/seaf-server"), "-f", "-F", str(root), "-c", str(ccnet),
         "-d", str(data), "-p", str(pipe)],
        env=env, stdout=output, stderr=subprocess.STDOUT,
    ) as process:
        try:
            for _ in range(200):
                if process.poll() is not None:
                    break
                if socket.is_socket():
                    yield CompatClient(str(socket))
                    return
                time.sleep(0.05)
            raise RuntimeError(f"C 基线启动失败\n{log.read_text()[-4000:]}")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def expect(condition, operation: str):
    if not condition:
        raise ValueError(f"C 样本操作失败：{operation}")


def seed(client: CompatClient):
    for user in (OWNER, READER, MEMBER, WRITER, GUEST, DISABLED):
        result = client.add_emailuser(user, "fixture-password", int(user == OWNER), int(user != DISABLED))
        expect(result == 0, "add_emailuser")
    parent = client.create_group("Department", OWNER, None, -1)
    child = client.create_group("Team", OWNER, None, parent)
    unrelated = client.create_group("Unrelated", OWNER, None, 0)
    expect(min(parent, child, unrelated) > 0, "create_group")
    for user in (READER, MEMBER):
        expect(client.group_add_member(child, OWNER, user) == 0, "group_add_member")
    org = client.create_org("Example North", "example-north", OWNER)
    other_org = client.create_org("Example South", "example-south", OWNER)
    expect(min(org, other_org) > 0, "create_org")
    expect(client.add_org_user(org, READER, 0) == 0, "add_org_user")

    repos = {
        name: client.seafile_create_repo(name, "Synthetic permission fixture", OWNER, None,
                                         2, None, None)
        for name in ("origin", "priority", "groups", "ancestor", "public", "private", "personal")
    }
    expect(all(repos.values()), "seafile_create_repo")
    origin = repos["origin"]
    for path, dirname in (("/", "docs"), ("/docs", "near"), ("/docs/near", "deep"), ("/", "docset")):
        expect(client.post_dir(origin, path, dirname, OWNER) == 0, "post_dir")
    for repo, user in (("origin", GUEST), ("priority", READER), ("personal", READER)):
        expect(client.add_share(repos[repo], OWNER, user, "r") == 0, "add_share")
    for name, group, permission in (
        ("priority", child, "rw"),
        ("groups", parent, "r"),
        ("groups", child, "rw"),
        ("ancestor", parent, "r"),
    ):
        expect(client.group_share_repo(repos[name], group, OWNER, permission) == 0, "group_share_repo")
    expect(client.set_inner_pub_repo(repos["public"], "r") == 0, "set_inner_pub_repo")

    for path, user, perm in (("/docs", READER, "r"), ("/docs", WRITER, "r"),
                             ("/docs/near", WRITER, "rw")):
        expect(client.share_subdir_to_user(origin, path, OWNER, user, perm, ""), "share_subdir_to_user")
    for path, perm in (("/docs", "r"), ("/docs/near", "rw")):
        expect(client.share_subdir_to_group(origin, path, OWNER, parent, perm, ""), "share_subdir_to_group")
    for name, path in (("deep", "/docs/near/deep"), ("sibling", "/docset")):
        repos[name] = client.create_virtual_repo(origin, path, name, "Synthetic virtual repo", OWNER, "")
        expect(repos[name], "create_virtual_repo")
    return repos, (parent, child, unrelated), (org, other_org)


def capture(client: CompatClient, cases: list):
    recorded = []
    for name, request, wanted in cases:
        reply = call_raw(client, request)
        if wanted is not UNSPECIFIED and reply != {"ret": wanted}:
            raise ValueError(f"C 样本未建立预期语义：{name}")
        recorded.append({"name": name, "request": request, "raw": redact(reply)})
    return recorded


def identity_cases(groups: tuple, orgs: tuple):
    parent, child, unrelated = groups
    org, other_org = orgs
    return [
        ("active-user", ["get_emailuser", OWNER], UNSPECIFIED),
        ("disabled-user", ["get_emailuser", DISABLED], UNSPECIFIED),
        ("uppercase-email", ["get_emailuser", READER.upper()], UNSPECIFIED),
        ("missing-user", ["get_emailuser", MISSING], None),
        ("null-email", ["get_emailuser", None], UNSPECIFIED),
        ("numeric-email", ["get_emailuser", 7], UNSPECIFIED),
        ("direct-groups", ["get_groups", READER, 0], UNSPECIFIED),
        ("ancestor-groups", ["get_groups", READER, 1], UNSPECIFIED),
        ("multiple-direct-groups", ["get_groups", OWNER, 0], UNSPECIFIED),
        ("multiple-ancestor-groups", ["get_groups", OWNER, 1], UNSPECIFIED),
        ("no-groups", ["get_groups", GUEST, 1], UNSPECIFIED),
        ("null-group-user", ["get_groups", None, 1], UNSPECIFIED),
        ("uppercase-group-user", ["get_groups", READER.upper(), 1], None),
        ("get-child", ["get_group", child], UNSPECIFIED),
        ("missing-group", ["get_group", 99999], None),
        ("invalid-group", ["get_group", -1], UNSPECIFIED),
        ("all-members", ["get_group_members", child, -1, -1], UNSPECIFIED),
        ("members-page-one", ["get_group_members", child, 0, 2], UNSPECIFIED),
        ("members-negative-start", ["get_group_members", child, -5, 2], UNSPECIFIED),
        ("members-page-two", ["get_group_members", child, 2, 2], UNSPECIFIED),
        ("members-page-empty", ["get_group_members", child, 9, 2], UNSPECIFIED),
        ("missing-group-members", ["get_group_members", 99999, 0, 2], UNSPECIFIED),
        ("direct-member", ["is_group_user", child, READER, 0], 1),
        ("not-direct-parent-member", ["is_group_user", parent, READER, 0], 0),
        ("descendant-is-member", ["is_group_user", parent, READER, 1], 1),
        ("unrelated-member", ["is_group_user", unrelated, READER, 1], 0),
        ("invalid-membership-group", ["is_group_user", -1, READER, 1], UNSPECIFIED),
        ("null-membership-user", ["is_group_user", child, None, 1], UNSPECIFIED),
        ("existing-org", ["get_org_by_id", org], UNSPECIFIED),
        ("missing-org", ["get_org_by_id", 99999], None),
        ("invalid-org", ["get_org_by_id", 0], UNSPECIFIED),
        ("string-org-id", ["get_org_by_id", str(org)], UNSPECIFIED),
        ("belongs-to-org", ["org_user_exists", org, READER], 1),
        ("isolated-from-org", ["org_user_exists", other_org, READER], 0),
        ("missing-org-membership", ["org_user_exists", 99999, READER], 0),
        ("uppercase-org-user", ["org_user_exists", org, READER.upper()], 0),
        ("null-org-user", ["org_user_exists", org, None], UNSPECIFIED),
    ]


def permission_cases(repos: dict):
    cases = [
        ("owner", "private", OWNER, "rw"),
        ("personal-before-group", "priority", READER, "r"),
        ("group-rw-wins", "groups", MEMBER, "rw"),
        ("ancestor-group", "ancestor", MEMBER, "r"),
        ("public-fallback", "public", GUEST, "r"),
        ("private-denied", "private", GUEST, None),
        ("personal-granted", "personal", READER, "r"),
        ("virtual-source-owner", "deep", OWNER, "rw"),
        ("virtual-closest-user", "deep", WRITER, "rw"),
        ("virtual-closest-group", "deep", MEMBER, "rw"),
        ("virtual-ancestor-user-before-group", "deep", READER, "r"),
        ("virtual-origin-fallback", "deep", GUEST, "r"),
        ("virtual-sibling-not-shared", "sibling", READER, None),
        ("empty-user", "private", "", None),
    ]
    return [
        *[(name, ["check_permission", repos[repo], user], wanted)
          for name, repo, user, wanted in cases],
        ("ce-path-near", ["check_permission_by_path", repos["deep"], "/docs/near", READER], "r"),
        ("ce-path-unrelated", ["check_permission_by_path", repos["deep"], "/docset", READER], "r"),
        ("ce-null-path", ["check_permission_by_path", repos["deep"], None, READER], "r"),
        ("unknown-repo", ["check_permission", UNKNOWN_REPO, READER], None),
        ("invalid-repo", ["check_permission", "invalid", READER], UNSPECIFIED),
        ("null-repo", ["check_permission", None, READER], UNSPECIFIED),
        ("missing-user-argument", ["check_permission", repos["origin"]], UNSPECIFIED),
    ]


def export_db(root: Path, dest: Path):
    dest.mkdir(parents=True)
    for name, relative in DATABASES.items():
        shutil.copyfile(root / relative, dest / name)


def generate(source: Path, prefix: Path, out: Path):
    commit = subprocess.check_output(["git", "-C", source, "rev-parse", "HEAD"], text=True).strip()
    if commit != C_COMMIT:
        raise ValueError(f"C 源码须位于 {C_COMMIT}，当前为 {commit}")
    if out.exists():
        raise FileExistsError(f"请选择新的样本输出目录：{out}")
    with TemporaryDirectory(prefix="sf-v2-") as work:
        root, fixture = Path(work) / "run", Path(work) / "fixture"
        initialize(source, root)
        (fixture / "config").mkdir(parents=True)
        (fixture / "expected").mkdir()
        groups = {}
        for name, cloud in (("standard", False), ("cloud", True)):
            (fixture / "config" / f"{name}.conf").write_text(CONFIG.format(cloud=str(cloud).lower()))

        def record(name, client, cases, snapshot="granted", config="standard"):
            cases_path = f"expected/{name}.json"
            write_json(fixture / cases_path, capture(client, cases))
            groups[name] = {"snapshot": snapshot, "config": f"config/{config}.conf", "cases": cases_path}

        with c_server(prefix, root) as client:
            repos, memberships, orgs = seed(client)
            record("identity", client, identity_cases(memberships, orgs))
            record("permissions", client, permission_cases(repos))
        export_db(root, fixture / "db/granted")
        with tarfile.open(fixture / "storage.tar.gz", "w:gz") as archive:
            archive.add(root / "data/storage", arcname="storage")

        with c_server(prefix, root, profile="cloud", cloud=True) as client:
            record("cloud", client, [
                ("public-fallback-disabled", ["check_permission", repos["public"], GUEST], None),
                ("public-owner", ["check_permission", repos["public"], OWNER], "rw"),
                ("group-sharing-still-active", ["check_permission", repos["groups"], MEMBER], "rw"),
                ("personal-sharing-still-active", ["check_permission", repos["personal"], READER], "r"),
            ], config="cloud")

        with c_server(prefix, root, profile="revoked") as client:
            expect(client.group_remove_member(memberships[1], OWNER, MEMBER) == 0, "group_remove_member")
            expect(client.remove_share(repos["personal"], OWNER, READER) == 0, "remove_share")
            record("revoked", client, [
                ("removed-group-member", ["check_permission", repos["groups"], MEMBER], None),
                ("removed-ancestor-membership", ["check_permission", repos["ancestor"], MEMBER], None),
                ("removed-personal-share", ["check_permission", repos["personal"], READER], None),
                ("unrelated-personal-share", ["check_permission", repos["priority"], READER], "r"),
            ], snapshot="revoked")
        export_db(root, fixture / "db/revoked")
        write_json(fixture / "manifest.json", {
            "fixture": "v2",
            "c_commit": commit,
            "scenario_sets": groups,
            "sha256": {str(path.relative_to(fixture)): sha256(path)
                       for path in sorted(fixture.rglob("*")) if path.is_file()},
        })
        shutil.copytree(fixture, out)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    parser.add_argument("prefix", type=Path)
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    generate(args.source, args.prefix, args.out)


if __name__ == "__main__":
    main()
