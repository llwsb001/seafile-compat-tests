"""真实原客户端请求、自动事件及逐条核实后的跨副本摘要。"""

import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
model = SimpleNamespace(**runpy.run_path(str(HERE / "library_template_objects.py")))
fx, require = model.fx, model.require
first, cc, sql = fx.first, fx.cc, fx.sql
POP, MAPPING = ["pop_event", "seaf_server.event"], "get_system_default_repo_id"
GET, OWNER = "seafile_get_repo", "seafile_get_repo_owner"
HANDOFF, VERIFY = fx.PHASES[2:]


def plan(phase, expanded, events, extra):
    yield "mapping", [MAPPING]
    for i in range(events):
        yield f"event-{i}", POP
    yield "drained", POP
    if extra:
        yield "new-owner", [OWNER, "$new"]
    yield "owner", [OWNER, "$repo"]
    yield "repo", [GET, "$repo"]
    yield "commit", [first.COMMIT, "$repo", 1, "$head"]
    for path in ["/", *(model.DIRECTORIES if expanded else ())]:
        yield "list" + path, [first.LIST, "$repo", "$head", path]
    if expanded:
        for path in model.FILES:
            yield "lookup" + path, [first.LOOKUP, "$repo", path]
    if phase == HANDOFF:
        yield "write", [sql.POST, "$repo", "/", model.HANDOFF, model.OWNER]
        yield "c-event", POP
        yield "c-drained", POP
    if phase == VERIFY:
        yield "written", [first.LOOKUP, "$repo", "/" + model.HANDOFF]


def execute(api, server, steps, symbols):
    requests = [cc.substitute(request, symbols) for _, request in steps]
    evidence = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
    payload = dict(evidence, client_sha256=fx.CLIENT_SHA256, requests=requests, queries={})
    calls = server.run(HERE / "repo_create_probe.py", payload)["calls"]
    frames, result = [], {}
    for (name, symbolic), request, call in zip(steps, requests, calls, strict=True):
        require(call["request"] == api.digest(request), f"{name} 实际请求不符")
        frames.append([call["request"], hashlib.sha256(call["text"].encode()).hexdigest(),
                       api.digest(call["typed"])])
        result[name] = {**call, "request": symbolic}
    return result, api.digest(frames)


def event(api, cases, phase, path, call, obj, window):
    actual = json.loads(call["text"])["ret"]
    require(isinstance(actual, dict) and set(actual) == {"content", "ctime"}, "缺少模板事件或结构不符")
    stamp = sql.in_window(actual["ctime"], window)
    require(obj["ctime"] <= stamp <= call["window"][0], "事件时间早于提交或晚于消费")
    content = json.dumps({"msg_type": "repo-update", "repo_id": obj["repo_id"], "commit_id": obj["commit_id"]})
    first.record(api, cases, phase + "-event-" + path, call, {"content": content, "ctime": stamp},
                 ("content", "ctime"))
    return {"path": path, "head": obj["commit_id"], "root": obj["root_id"], "parent": obj["parent_id"],
            "ctime": obj["ctime"], "event_ctime": stamp, "window": window}


def readback(api, cases, phase, calls, h, mapping, order, window):
    def check(name, value, mask=()):
        first.record(api, cases, phase + "-" + name, calls[name], value if mask else {"ret": value}, mask)

    # 原客户端探针还逐次核对实际 socket 对端、请求参数、完整原文对应的解码。
    call = calls["mapping"]
    expected = {"ret": mapping}
    require(call["text"] == first.compact(expected) and call["typed"] == expected, "默认库 RPC 映射不符")
    if mapping is not None:
        call.update(text=first.compact({"ret": "$repo"}), typed={"ret": "$repo"})
    check("mapping", "$repo" if mapping is not None else None)
    updates = [event(api, cases, phase, path, calls[f"event-{i}"], h.commits[i + 1], window)
               for i, path in enumerate(order)]
    require([u["event_ctime"] for u in updates] == sorted(u["event_ctime"] for u in updates), "事件时间倒序")
    check("drained", None)
    if "new-owner" in calls:
        check("new-owner", model.OWNER.lower())
    check("owner", model.OWNER.lower())
    obj, rid = h.commits[-1], h.repo
    check("repo", {
        "id": rid, "repo-id": rid, "store-id": rid, "name": model.TITLE, "repo-name": model.TITLE,
        "desc": model.DESCRIPTION, "repo-desc": model.DESCRIPTION, "version": 1, "is-virtual": False,
        "last-modifier": model.OWNER.lower(), "last-modify": obj["ctime"], "last-modified": obj["ctime"],
        "head-cmmt-id": h.head, "root": obj["root_id"], "size": h.size, "file-count": len(h.entries),
    }, ("id", "repo-id", "store-id", "last-modify", "last-modified", "head-cmmt-id", "root"))
    check("commit", {
        "id": h.head, "repo-id": rid, "root-id": obj["root_id"], "ctime": obj["ctime"],
        "creator": model.v1.ZERO, "creator-name": model.OWNER.lower(), "desc": obj["description"],
        "parent-id": obj["parent_id"], "second-parent-id": None, "version": 1,
    }, ("id", "repo-id", "root-id", "ctime", "parent-id"))
    for path in sorted(h.tree):
        children = h.tree[path]
        entries = [first.dirent(children[key]) for key in sorted(children, reverse=True)]
        check("list/" + path, entries or None, ("obj-id", "mtime") if entries else ())
    if len(h.tree) > 1:
        for path in model.FILES:
            parent, _, name = path[1:].rpartition("/")
            check("lookup" + path, h.tree[parent][name]["id"])
    if phase == HANDOFF:
        check("write", 0)
    elif phase == VERIFY:
        check("written", model.v1.ZERO)
    return updates


def written(api, cases, calls, h):
    update = event(api, cases, HANDOFF, model.HANDOFF, calls["c-event"], h.commits[-1], calls["write"]["window"])
    first.record(api, cases, HANDOFF + "-c-drained", calls["c-drained"], {"ret": None})
    return update
