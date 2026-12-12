"""对照 v2 授权、目录访问、云模式和两种撤权场景。"""

import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
data = SimpleNamespace(**runpy.run_path(str(HERE / "permission_data.py")))
cc = SimpleNamespace(**runpy.run_path(str(HERE / "ccnet_fixture.py")))
require = data.require
CLOUD = "[general]\ncloud_mode=true\n"
ORIGIN = "f2207773-8420-47d0-8f7c-dd8d7aeb1ea9"
ROOT_DIR = "fba017ac82c007510a4dbd3436063c5e9e978675"
DOCS = "daa1e795-8e28-439a-956c-ee6eb953ae57"
DOCS_DIR = "22f820445459a631a8f055a9d97113e5db9fba3c"
PUBLIC = "0abbbe55-c591-46ff-9d59-b79035a6aed8"
GROUP = "2dc71703-f10e-4d15-ad38-42b7572d97b4"
PERSONAL = "d0e8d3ca-9855-4f51-a8dc-af711a6638d9"
ZERO = "0" * 40
OWNER = "owner@example.test"
READER = "reader@example.test"
GUEST = "guest@example.test"
MEMBER = "member@example.test"


def listing(name, rid=ORIGIN, path="/", oid=ROOT_DIR, user=OWNER, start=0, limit=-1, **expected):
    return {"name": name, "request": ["list_dir_with_perm", rid, path, oid, user, start, limit], **expected}


def cases(name):
    require(name in ("permissions", "revoked", "cloud"), "未知授权场景")
    requests = json.loads(data.checked(f"expected/{name}.json").read_bytes())
    if name == "cloud":
        return requests + [
            listing("cloud-public-denied", PUBLIC, oid=ZERO, user=GUEST, error="Access denied"),
            listing("cloud-owner", PUBLIC, oid=ZERO, entries=[]),
            listing("cloud-direct-user", PERSONAL, oid=ZERO, user=READER, entries=[]),
        ]
    if name == "revoked":
        return requests + [
            listing("revoked-group-denied", GROUP, oid=ZERO, user=MEMBER, error="Access denied"),
            listing("revoked-personal-denied", PERSONAL, oid=ZERO, user=READER, error="Access denied"),
        ]
    return requests + [
        {"name": "null-user", "request": ["check_permission", ORIGIN, None]},
        {"name": "case-sensitive-owner", "request": ["check_permission", ORIGIN, OWNER.upper()]},
        {"name": "case-sensitive-recipient", "request": ["check_permission", ORIGIN, GUEST.upper()]},
        {"name": "path-invalid", "request": ["check_permission_by_path", "invalid", "/", OWNER]},
        {"name": "path-no-user", "request": ["check_permission_by_path", ORIGIN, None, None]},
        {"name": "path-empty-user", "request": ["check_permission_by_path", ORIGIN, "/", ""]},
        listing("owner-root", entries=[("docs", "rw"), ("docset", "rw")], shared=["docs"]),
        listing("reader-root", user=GUEST, entries=[("docs", "r"), ("docset", "r")]),
        listing("no-implicit-origin", user=READER, error="Access denied"),
        listing("owner-subdir", path="/docs/", oid=DOCS_DIR, entries=[("near", "rw")], shared=["near"]),
        listing("owner-subdir-relative", path="docs", oid=DOCS_DIR, entries=[("near", "rw")], shared=["near"]),
        listing("virtual-reader", DOCS, "/", DOCS_DIR, READER, entries=[("near", "r")]),
        listing("group-allowed", GROUP, oid=ZERO, user=MEMBER, entries=[]),
        listing("personal-allowed", PERSONAL, oid=ZERO, user=READER, entries=[]),
        listing("public-allowed", PUBLIC, oid=ZERO, user=GUEST, entries=[]),
        listing("first-page", start=-1, limit=1, entries=[("docs", "rw")], shared=["docs"]),
        listing("second-page", start=1, limit=1, entries=[("docset", "rw")]),
        listing("zero-limit", start=0, limit=0, entries=[("docs", "rw"), ("docset", "rw")], shared=["docs"]),
        listing("past-end", start=50, entries=[]),
        listing("empty-directory", oid=ZERO, entries=[]),
        listing("absent-directory", oid="f" * 40, error="Bad dir id"),
        listing("absent-after-denial", oid="f" * 40, user=READER, error="Access denied"),
        listing("bad-repo", "invalid", error="Invalid repo id"),
        listing("null-directory-repo", None, None, None, None, error="Invalid repo id"),
        listing("null-path", path=None, oid=None, user=None, error="Invalid path"),
        listing("malformed-directory", oid="123", error="Invalid dir id"),
        listing("null-directory", oid=None, user=None, error="Invalid dir id"),
        listing("null-directory-user", user=None, error="Invalid user"),
        listing("empty-directory-user", user="", error="Access denied"),
        listing("unknown-repository", "00000000-0000-0000-0000-000000000000", error="Access denied"),
    ]


def run_profile(api, backend, root, db, name, original, candidate):
    cloud = CLOUD if name == "cloud" else ""
    expected = data.storage(api, root)
    before = data.database(api, root, db)
    steps = cases(name)
    for step in steps:
        if step["name"] == "case-sensitive-recipient":
            step["raw"] = {"ret": None if backend == "sqlite" else "r"}
    make = candidate if candidate is not None else api.CServer
    with TemporaryDirectory(prefix="permission-out-") as tmp:
        dest = Path(tmp)
        with make(root, db, config_append=cloud) as server:
            ev = server.evidence
            require(ev["backend"] == backend and "use_go_fileserver=false" in ev["config"]
                    and (CLOUD in ev["config"]) == bool(cloud), "服务端配置不符")
            if original is not None:
                require(all(ev[k] == original[k] for k in ("backend", "image", "config", "client")),
                        "实例使用的环境不同")
                require((ev["sha256"] != original["sha256"]) == (candidate is not None), "服务端身份不符")
            cc.connect(api, server)
            actual = server.run(HERE / "permission_probe.py", {"pid": ev["pid"], "cases": steps})
            require([s["name"] for s in actual] == [s["name"] for s in steps], "回放步骤不符")
            server.stop_and_export(dest)
        require(data.storage(api, dest) == expected, "权限读取意外改变了对象")
        require(data.database(api, dest, db) == before, "权限读取意外写回了数据库")
    return ev, {
        "cases": actual, "input_sha256": api.digest([before, expected]),
        "processes": [{k: ev[k] for k in ("container", "pid", "sha256")}],
        **({"mysql_uuid": db.query("SELECT @@server_uuid")} if db is not None else {}),
    }


def run(api, backend, candidate=None, *, sql_dir=None):
    require(backend in ("sqlite", "mysql"), "未知后端")
    with TemporaryDirectory(prefix="rpc-permission-") as tmp:
        roots, snapshots, sources = {}, {}, {}
        for snapshot in ("granted", "revoked"):
            root = Path(tmp) / snapshot
            root.mkdir()
            roots[snapshot] = root
            snapshots[snapshot], sources[snapshot] = data.prepare(api, backend, root, snapshot, sql_dir)
        expected, reports = {}, {"permissions": [], "cloud": [], "revoked": []}
        copies = [None, None] if candidate is None else [None, None, candidate]
        for factory in copies:
            with cc.sandbox(api, snapshots["granted"]) as db:
                for name, runs in reports.items():
                    snapshot = "revoked" if name == "revoked" else "granted"
                    if db is not None:
                        db.restore(snapshots[snapshot])
                        require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) ==
                                sources[snapshot]["mysql_image"], "MySQL 镜像与建表实例不同")
                    ev, report = run_profile(api, backend, roots[snapshot], db, name, expected.get(name), factory)
                    expected.setdefault(name, ev)
                    runs.append(report)
        result = {}
        for name, runs in reports.items():
            digest = cc.compare(api, runs, {"backend": backend, "container": None})
            result[name] = {"cases": runs[0]["cases"], "sha256": digest,
                            "config": expected[name]["config"],
                            "instances": [{k: v for k, v in row.items() if k != "cases"} for row in runs]}
        require(len({ev["sha256"] for ev in expected.values()}) == 1, "三组场景的 C 服务产物不一致")
        if candidate is not None:
            require(len({r[-1]["processes"][0]["sha256"] for r in reports.values()}) == 1, "候选程序变动")
        total = sum(len(p["cases"]) for p in result.values())
        return {"backend": backend, "candidate_checked": candidate is not None,
                "client": expected["permissions"]["client"], "c_revision": api.REVISION,
                "profiles": result, "sources": sources, "cases": total, "calls": 2 * total}
