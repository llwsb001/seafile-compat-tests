"""从 v7 取五组原请求与历史预期，保留各组的起点和阶段顺序。"""

from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
base = SimpleNamespace(**runpy.run_path(str(HERE / "zip_tasks_fixture.py")))
cc, require, PHASES = base.cc, base.require, base.PHASES
BASE = "real-fileserver-restart"
AUTH = "sync-permissions-and-peer-revocation"
LIVE = "sync-live-share-and-origin-status"
CLOUD = "sync-cloud-public-restricted"
QUOTA = "file-and-database-quota"
FILES = {
    "baseline": ((BASE,), "53710958e00dbaa06765ef9ca0172b291613f58e02f2a45f746fd0b1f3739be6",
                 "290d6b3ea325895605eaaa436207ff74ac2aa50437e076288fa36683583df19b"),
    "auth": ((AUTH, LIVE, CLOUD), "ec2b851605bea5333a16f2f630b311f40431f1d358958630f6a5fee92389f2b7",
             "4fa20c711b6687d7bfe353acd93cbb0dae272aa2574ab53894daa79cf350bd03"),
    "quota": ((QUOTA,), "3a40e673f745f20bd228935e8e8b8a966d799b7b7d4c9e1f6afeec893ba97da9",
              "2bcf1b6f6e33bf211996caf61cf55b908bff373e29e8643dfd7409e543185bff"),
}
ISSUE = "seafile_generate_repo_token"
CLOUD_CONFIG = "[general]\ncloud_mode=true\n"
PERM, HEAD, COMMIT = "permission-check/", "commit/HEAD", "commit/{head}"
MISSING = "00000000-0000-4000-8000-000000000000"
PERSONAL = "d0e8d3ca-9855-4f51-a8dc-af711a6638d9"
ABSENT = "a" * 40


def get(name, repo, endpoint, alias=None, **query):
    spec = {"method": "GET", "path": "/repo/{" + repo + "}/" + endpoint}
    if alias:
        spec["headers"] = {"Seafile-Repo-Token": "$" + alias}
    if query:
        spec["query"] = query
    return {"name": name, "http": spec}


def supplement(profiles):
    basic, auth, live, cloud, quota = (profiles[k] for k in (BASE, AUTH, LIVE, CLOUD, QUOTA))
    basic["symbols"]["missing"] = MISSING
    basic["steps"] += [
        get("missing-head-token", "repo", HEAD),
        get("missing-commit-token", "repo", COMMIT),
        get("missing-quota-token", "repo", "quota-check/", delta=1),
        get("absent-library-head", "missing", HEAD),
        get("absent-library-permission", "missing", PERM, op="download"),
        get("absent-commit", "repo", "commit/" + ABSENT, "sync_token"),
        get("op-required", "repo", PERM, "sync_token"),
        get("unknown-operation", "repo", PERM, "sync_token", op="read"),
        get("short-client-id", "repo", PERM, "sync_token", op="download", client_id="short"),
        get("short-version", "repo", PERM, "sync_token", op="download", client_ver="9.0"),
        get("non-numeric-version", "repo", PERM, "sync_token", op="download", client_ver="9.a.1"),
        get("version-with-suffix", "repo", PERM, "sync_token", op="download", client_ver="9.0.0-beta"),
        get("name-only", "repo", PERM, "sync_token", op="download", client_name="桌面+端"),
        get("device-only", "repo", PERM, "sync_token", op="download", client_id="c" * 40),
        get("new-device", "repo", PERM, "sync_token", op="download",
            client_id="c" * 40, client_name="桌面+端", client_ver="9.0.1"),
        get("update-device", "repo", PERM, "sync_token", op="upload",
            client_id="d" * 40, client_name="renamed", client_ver="9.0.2"),
    ]
    basic["steps"][-1]["http"]["headers"]["X-Forwarded-For"] = "192.0.2.19, 127.0.0.1"
    # Authorization 携带合法合成签发值。设备表取的是专用头，因此这一行的 token 应为 SQL NULL。
    alt = get("authorization-device", "repo", PERM, op="download",
              client_id="g" * 40, client_name="desk", client_ver="9.0.0")
    alt["http"]["headers"] = {"Authorization": "$sync_token"}
    basic["steps"].append(alt)
    for method in ("HEAD", "POST"):
        check = get(method.lower() + "-permission", "repo", PERM, "sync_token", op="upload")
        check["http"]["method"] = method
        basic["steps"].append(check)
    auth["steps"] += [
        get("read-nested-head", "nested", HEAD, "nested_token"),
        get("read-nested-commit", "nested", "commit/{nested_head}", "nested_token"),
        get("denied-guest-commit", "private", "commit/{private_head}", "guest_token"),
        get("revoked-device-permission", "priority", PERM, "reader_token", op="download"),
    ]
    # 只在独立副本内改变一个本组未引用的库。分支仍有记录，但所指对象不存在。
    live["symbols"]["damaged"] = PERSONAL
    live["seed"].append({"sql": "UPDATE Branch SET commit_id=? WHERE repo_id=? AND name='master'",
                         "params": [ABSENT, "$damaged"]})
    live["steps"] += [
        get("missing-head-object", "damaged", PERM, op="download"),
        get("read-origin-head", "origin", HEAD, "origin_token"),
        get("read-origin-commit", "origin", "commit/{origin_head}", "origin_token"),
        get("read-virtual-commit", "nested", "commit/{nested_head}", "virtual_token"),
        get("origin-commit-not-in-virtual", "nested", "commit/{origin_head}", "virtual_token"),
        {"name": "restore-origin-write", "rpc": ["set_repo_status", "$origin", 0]},
        get("origin-normal-upload", "origin", PERM, "origin_token", op="upload"),
        get("virtual-normal-upload", "nested", PERM, "virtual_token", op="upload"),
        {"name": "mark-origin-readonly", "rpc": ["set_repo_status", "$origin", 1]},
        get("virtual-readonly-again", "nested", PERM, "virtual_token", op="upload"),
    ]
    quota["steps"] += [
        get("delta-" + name, "repo", "quota-check/", "origin_token", delta=value)
        for name, value in (("empty", ""), ("fraction", "1.5"), ("trailing-text", "350x"),
                            ("negative", -1), ("zero", 0), ("leading-zeros", "00350"),
                            ("above-limit", 351), ("large", 4294967296))
    ]
    for method in ("HEAD", "POST"):
        check = get(method.lower() + "-quota", "repo", "quota-check/", "origin_token", delta=1)
        check["http"]["method"] = method
        quota["steps"].append(check)
    for phase, prefix in zip(PHASES[1:], ("restart-", "handoff-"), strict=True):
        basic[phase].append(get(prefix + "commit", "repo", COMMIT, "sync_token"))
        live[phase] += [
            get(prefix + "share-removed", "private", PERM, "shared_token", op="download"),
            get(prefix + "virtual-readonly", "nested", PERM, "virtual_token", op="upload"),
            get(prefix + "virtual-download", "nested", PERM, "virtual_token", op="download"),
        ]
        cloud[phase].append(get(prefix + "cloud-public", "public", PERM, "public_token", op="download"))
    basic["after_c_handoff"] += [
        {"name": "handoff-issue", "rpc": [ISSUE, "$repo", "$owner"], "capture": "handoff_token"},
        get("handoff-read-new-token", "repo", HEAD, "handoff_token"),
    ]


def with_events(steps):
    out = []
    for step in steps:
        out.append(step)
        if PERM in step.get("http", {}).get("path", ""):
            out.append({"name": step["name"] + "-event", "rpc": ["pop_event", "seaf_server.event"]})
    for queue in ("event", "stats"):
        out.append({"name": steps[-1]["name"] + "-drain-" + queue, "rpc": ["pop_event", "seaf_server." + queue]})
    return out


def plan():
    manifest = cc.frozen("v7/manifest.json", base.MANIFEST)
    require(manifest["v2_manifest_sha256"] == base.data.MANIFEST, "v7 权限快照不符")
    profiles = {}
    counts = []
    for file, (names, requests, history) in FILES.items():
        items = cc.frozen(f"v7/{file}.json", requests)["profiles"]
        responses = cc.frozen(f"v7/{file}.expected.json", history)
        for name in names:
            p = profiles[name] = items[name]
            require(p["management"] and p["snapshot"] == ("cloud" if name == CLOUD else "permissions"),
                    "v7 场景配置不符")
            for phase in PHASES:
                for step, answer in zip(p.setdefault(phase, []), responses[name].get(phase, []), strict=True):
                    require(step["name"] == answer["name"], "冻结步骤和历史响应错位")
                    step["history"] = answer
            counts.append(sum(len(p[phase]) for phase in PHASES))
    require(counts == [6, 30, 12, 2, 14] and profiles[QUOTA]["config"] == {"quota": {"default": "1K"}},
            "同步冻结步骤或配额配置不符")
    supplement(profiles)
    for p in profiles.values():
        for phase in PHASES:
            p[phase] = with_events(p[phase])
    return profiles
