"""保持 v7 同步读取四组原始请求的相对顺序，追加同副本重启和 C 接管检查。"""

from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
access = SimpleNamespace(**runpy.run_path(str(HERE / "sync_access_plan.py")))
base, cc, require = access.base, access.cc, access.require
PHASES, ISSUE = access.PHASES, access.ISSUE
TREE, ACCESS, ENC, NOTIFY = "tree-and-heads", "permissions-and-accessible", "encrypted-objects", "notification-enabled"
REQUESTS = "6914acfa6761b192e389f369fb7df10e7d1ce3ee59c0a2e30fb7134f7a4c2d72"
HISTORY = "a334201c831e1015ea33ac4be263a3eff6e9219c444acb691faf6997fc47325b"
ARCHIVE = "4315bea79b043485ee0887ee1471db2fd45ac9f7a390c445cdd3cd7ebda12cc4"
ROOTS = {
    "origin_root": "fba017ac82c007510a4dbd3436063c5e9e978675",
    "docs_root": "22f820445459a631a8f055a9d97113e5db9fba3c",
    "near_root": "ac86bc1bc796bd5db90f8b6ce6a1c14a1c3de07e",
}


def post(name, repo, endpoint, body, alias="sync"):
    step = access.get(name, repo, endpoint + "/", alias)
    step["http"].update(method="POST", json=body)
    return step


def tree(name, repo, alias="sync", **query):
    return access.get(name, repo, "fs-id-list/", alias, **{"server-head": "$" + repo + "_head", **query})


def supplement(profiles):
    normal, shared, encrypted, notify = (profiles[k] for k in (TREE, ACCESS, ENC, NOTIFY))
    for spec in normal, shared:
        spec["symbols"].update(ROOTS)
    normal["steps"] += [
        tree("dir-only-zero", "origin", **{"dir-only": "0"}),
        tree("missing-client-tree", "origin", **{"client-head": "$missing_oid"}),
        tree("bad-client-tree", "origin", **{"client-head": "bad"}),
        access.get("no-server-tree", "origin", "fs-id-list/", "sync"),
        post("origin-check", "origin", "check-fs",
             ["$missing_oid", "$origin_root", "$docs_root", "$empty_oid", "$missing_oid"]),
        {"name": "owner-accessible", "http": {"method": "GET", "path": "/accessible-repos/",
            "headers": {"Seafile-Repo-Token": "$sync"}, "query": {"repo_id": "$origin"}, "response": "json"}},
        post("origin-pack", "origin", "pack-fs", ["$origin_root", "$docs_root", "$near_root", "$docs_root"]),
        post("bad-after-valid", "origin", "pack-fs", ["$near_root", "bad", "$docs_root"]),
        access.get("origin-empty-map", "origin", "block-map/{empty_oid}", "sync"),
        {"name": "empty-head-multi", "http": {"method": "POST", "path": "/repo/head-commits-multi/", "json": []}},
    ]
    shared["steps"] += [
        access.get("virtual-download", "virtual", access.PERM, "virtual_sync", op="download"),
        access.get("virtual-commit", "virtual", "commit/{virtual_head}", "virtual_sync"),
        tree("virtual-tree", "virtual", "virtual_sync"),
        post("virtual-check", "virtual", "check-fs", ["$near_root", "$missing_oid", "$docs_root"], "virtual_sync"),
        post("virtual-pack", "virtual", "pack-fs", ["$near_root", "$docs_root"], "virtual_sync"),
        access.get("virtual-empty-map", "virtual", "block-map/{empty_oid}", "virtual_sync"),
        post("wrong-library-pack", "virtual", "pack-fs", ["$docs_root"], "sync"),
        {"name": "issue-private", "rpc": [ISSUE, "$private", "$reader"], "capture": "private_sync"},
        tree("unshared-tree", "private", "private_sync"),
        post("unshared-pack", "private", "pack-fs", ["$missing_oid"], "private_sync"),
        access.get("unshared-block", "private", "block/{missing_oid}", "private_sync"),
        access.get("unshared-map", "private", "block-map/{empty_oid}", "private_sync"),
    ]
    encrypted["steps"] += [
        tree("encrypted-dir-only-zero", "enc", **{"dir-only": "0"}),
        post("encrypted-duplicates", "enc", "pack-fs", ["$enc_file", "$enc_root", "$enc_file"]),
        post("encrypted-check-order", "enc", "check-blocks",
             ["$missing_oid", "$enc_block", "$enc_file", "$empty_oid", "$missing_oid"]),
    ]
    notify["steps"].append(access.get("notification-mismatch", "private", "jwt-token", "sync"))
    for phase, prefix in zip(PHASES[1:], ("restart-", "handoff-"), strict=True):
        normal[phase] = [
            tree(prefix + "tree", "origin"),
            post(prefix + "pack", "origin", "pack-fs", ["$docs_root", "$origin_root"]),
            access.get(prefix + "disabled", "origin", "jwt-token", "sync"),
        ]
        shared[phase] = [
            {"name": prefix + "accessible", "http": shared["steps"][1]["http"]},
            post(prefix + "virtual-pack", "virtual", "pack-fs", ["$docs_root", "$near_root"], "virtual_sync"),
            access.get(prefix + "virtual-download", "virtual", access.PERM, "virtual_sync", op="download"),
            tree(prefix + "unshared-tree", "private", "private_sync"),
        ]
        encrypted[phase] = [
            post(prefix + "sealed-pack", "enc", "pack-fs", ["$enc_file", "$enc_root"]),
            access.get(prefix + "sealed-map", "enc", "block-map/{enc_file}", "sync"),
            access.get(prefix + "sealed-block", "enc", "block/{enc_block}", "sync"),
        ]
        notify[phase] = [
            access.get(prefix + "jwt", "origin", "jwt-token", "sync"),
            access.get(prefix + "jwt-denied", "origin", "jwt-token"),
        ]
    notify["after_c_handoff"] += [
        {"name": "handoff-issue", "rpc": [ISSUE, "$origin", "$owner"], "capture": "new_sync"},
        access.get("handoff-new-jwt", "origin", "jwt-token", "new_sync"),
    ]


def with_events(steps):
    out = []
    for step in access.with_events(steps):
        out.append(step)
        if "/block/" in step.get("http", {}).get("path", ""):
            out.append({"name": step["name"] + "-stats", "rpc": ["pop_event", "seaf_server.stats"]})
    return out


def plan():
    manifest = cc.frozen("v7/manifest.json", base.MANIFEST)
    profiles = cc.frozen("v7/sync-read.json", REQUESTS)["profiles"]
    history = cc.frozen("v7/sync-read.expected.json", HISTORY)
    require(manifest["v2_manifest_sha256"] == base.data.MANIFEST and profiles.keys() == history.keys()
            and {k: len(p["steps"]) for k, p in profiles.items()} == {TREE: 15, ACCESS: 8, ENC: 15, NOTIFY: 3},
            "v7 权限快照或同步读取步骤不符")
    require(profiles[ENC]["archive"] == {"path": "v5/encryption-data.tar.gz", "sha256": ARCHIVE},
            "v5 加密快照不符")
    for name, spec in profiles.items():
        require(spec["snapshot"] == "permissions" and spec["management"] and
                spec.get("notification", False) == (name == NOTIFY), "v7 同步读取配置不符")
        for step, answer in zip(spec["steps"], history[name]["steps"], strict=True):
            require(step["name"] == answer["name"], "冻结步骤与历史响应错位")
            step["history"] = answer
    supplement(profiles)
    for spec in profiles.values():
        for phase in PHASES:
            spec[phase] = with_events(spec[phase])
    return profiles
