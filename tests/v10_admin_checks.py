"""独立核实已发布历史、停写状态、Web 读回和两个实际桌面。"""

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
inputs = SimpleNamespace(**runpy.run_path(str(HERE / "v10_admin_case.py")))
objects = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_fixture.py")))
target, sql, v1, require = objects.target, objects.sql, objects.v1, objects.require
STEPS = {
    "rename": ("Changed library name or description", {}),
    "nested": ('Added directory "shared/nested"', {}),
    "seed": ('Added "seed.md".', inputs.SEED),
    "single": ('Added "single.txt"', {"single.txt": inputs.IMPORTS["single.txt"]}),
    "batch": ('Added "batch-one.txt" and 1 more files.', dict(list(inputs.IMPORTS.items())[1:])),
    "continued": ('Added "c-continued.txt".', inputs.AFTER),
}


def listeners(process, observed):
    expected = {key: process[key] for key in ("pid", "binary", "sha256", "socket")}
    expected.update(host="127.0.0.1", port=8082)
    require(observed == {"before": expected, "after": expected}, "阶段前后的核心监听与启动进程不符")


def start(root, source):
    repo = source["repo"]
    history = v1.History(repo)
    commit = objects.commit(root, repo, source["head"])
    history.store("commits", json.dumps(commit).encode())
    history.commits.append(commit)
    return history, history.verify(root)


def directory(root, repo, oid):
    return json.loads(objects.object_data(root, repo, "fs", oid))["dirents"]


def folder_entry(name, oid, stamp):
    return dict(id=oid, mode=0o40000, mtime=stamp, name=name)


def nested_dir(root, history, entry, window):
    """mkdir_with_parents 还会写出仅含空 shared 的中间根，核对其时间和内容。"""
    child, = directory(root, history.repo, entry["id"])
    nested = folder_entry("nested", v1.ZERO, sql.in_window(child["mtime"], window))
    oid = history.directory([nested])
    intermediate = []
    for path in (root / "seafile-data/storage/fs" / history.repo).glob("*/*"):
        rows = json.loads(objects.object_data(root, history.repo, "fs", path.parent.name + path.name))
        if len(rows.get("dirents", [])) == 1:
            item, = rows["dirents"]
            if item["name"] == "shared" and item["id"] == v1.ZERO:
                intermediate.append(item)
    scratch, = intermediate
    early = sql.in_window(scratch["mtime"], window)
    require(early <= nested["mtime"] <= entry["mtime"], "建目录时间顺序有误")
    history.directory([folder_entry("shared", v1.ZERO, early)])
    return folder_entry("shared", oid, sql.in_window(entry["mtime"], window))


def published(root, history, result):
    """以各次实际发布时间为界，按输入重建提交、目录项、文件和块。"""
    names = ("continued",) if result["phase"] == "takeover" else tuple(STEPS)[:-1]
    heads = result["heads"]
    require(heads.keys() == {"before", *names} and heads["before"] == history.head, "发布步骤或起点不符")
    trace = []
    for label in names:
        description, files = STEPS[label]
        previous = history.commits[-1]
        actual = objects.commit(root, history.repo, heads[label])
        stamp = sql.in_window(actual["ctime"], result["window"])
        interval = (max(previous["ctime"], result["window"][0]), stamp)
        entries = {} if label == "rename" else {
            entry["name"]: entry for entry in directory(root, history.repo, actual["root_id"])}
        if label == "nested":
            history.entries.append(nested_dir(root, history, entries["shared"], interval))
        for name, data in files.items():
            mtime = sql.in_window(entries[name]["mtime"], interval)
            history.store("blocks", data)
            oid = history.store("fs", v1.fs_bytes(v1.file_object(data)))
            history.entries.append(dict(name=name, id=oid, size=len(data), mode=0o100644,
                                        mtime=mtime, modifier=inputs.OWNER))
        history.entries.sort(key=lambda e: e["name"], reverse=True)
        oid = history.directory(history.entries) if history.entries else v1.ZERO
        expected = dict(previous, repo_name="v10-renamed", repo_desc="", description=description,
                        ctime=stamp, parent_id=history.head, root_id=oid)
        expected["commit_id"] = v1.commit_id(json.dumps(expected).encode())
        require(expected == actual, f"{label} 提交、父链或目录字节不符")
        history.store("commits", json.dumps(expected).encode())
        history.commits.append(expected)
        trace.append(dict(step=label, parent=actual["parent_id"], head=history.head, root=oid, ctime=stamp))
    require(result["head"] == history.head, "停写后 head 不符")
    return trace


def extra_commits(root, rows, history, other, first):
    """原版撤权后仍保留虚拟库及映射，转让只改变所有者。"""
    view, transfer = first["refs"]["view"], first["refs"]["transfer"]
    shared, = [entry for entry in history.entries if entry["name"] == "shared"]
    require(target(rows, "VirtualRepo", view)[2:] == [history.repo, "/shared", first["heads"]["nested"]]
            and not any(r[1] in (view, history.repo) for r in rows["SharedRepo"]), "虚拟库基准或撤权行不符")
    for repo, title, owner in ((transfer, "v10-transfer", inputs.READER), (view, "shared", inputs.OWNER)):
        head = target(rows, "Branch", repo)[3]
        actual = objects.commit(root, repo, head)
        stamp = sql.in_window(actual["ctime"], first["window"])
        expected = dict(history.commits[0], repo_id=repo, repo_name=title, ctime=stamp)
        if repo == view:
            expected.update(root_id=shared["id"], repo_desc=title, description=title)
        expected["commit_id"] = v1.commit_id(json.dumps(expected).encode())
        require(expected == actual and target(rows, "RepoOwner", repo)[2] == owner,
                "转让或分享的提交、库主不符")
        other[f"commits/{repo}/{head[:2]}/{head[2:]}"] = sha256(json.dumps(expected).encode()).hexdigest()


def sync(first, consumers, two):
    result = first["sync"]
    devices, heads = result["desktops"], first["heads"]
    pids = [first["process"]["pid"], first["hub"]["hub_pid"], first["hub"]["redis_pid"], result["notification_pid"]]
    require(set(devices) == set(inputs.DEVICES) and result["notification_sha256"] == consumers["notification_sha256"],
            "设备或通知服务不符")
    for index, label in enumerate(inputs.DEVICES):
        desk = devices[label]
        pids.append(desk["pid"])
        require(desk["sha256"] == consumers["desktop_sha256"] and desk["device"] == two.probe.device(label)
                and desk["root"] == str(two.probe.ROOT / label) and desk["port"] == 18081 + index, "设备身份不符")
        link, = desk["links"]
        require(link["subscriptions"] == 1 and link.get("heartbeat") is True
                and link["updates"] == [heads["single"], heads["batch"]],
                "未收到两次导入的订阅更新")
        requests = Counter()
        for port, method, route, status in desk["requests"]:
            require(0 < port < 65536 and status == 200, "桌面请求失败")
            requests[method, route] += 1
        require(requests["GET", "block"] == 4 and requests["GET", "download"] == 3
                and requests["GET", "jwt-token"] == 1, "缺少克隆或增量请求")
        for step, oid, files in (("clone", heads["seed"], inputs.SEED), ("single", heads["single"], inputs.SINGLE),
                                 ("imported", heads["batch"], inputs.FILES)):
            require(result[step][label] == dict(head=oid, dirs=["shared", "shared/nested"],
                                                files=two.probe.manifest(files)), "两机分支或内容不符")
    require(len(set(pids)) == len(pids) and all(type(p) is int and p > 0 for p in pids), "消费进程不独立")
    entries = [dict(name=name, id=two.live.probe.file_id(data), size=len(data))
               for name, data in STEPS["batch"][1].items()]
    require(result["receipt"] == dict(single='{"ret":0}', batch=objects.first.compact({"ret": json.dumps(entries)})),
            "导入的原始 RPC 回执不符")


def database(api, rows, rest, counters, first, history):
    """先验证可变字段的引用，再仅替换已核对的 ID、秒值和设备凭据摘要。"""
    stable = deepcopy(rows)
    repo = history.repo
    require(target(rows, "RepoOwner", repo)[2] == inputs.OWNER
            and target(rows, "RepoInfo", repo)[2:] ==
            ["v10-renamed", history.commits[-1]["ctime"], 1, 0, inputs.OWNER, 0, None],
            "普通库所有者或摘要不符")
    for alias, rid in dict(work=repo, **first["refs"]).items():
        head = target(rows, "Branch", rid)[3]
        require(target(rows, "RepoHead", rid)[2] == "master", "分支名不符")
        if alias != "work":
            sql.in_window(target(rows, "RepoInfo", rid)[3], first["window"])
        for table, items in stable.items():
            for row in items:
                if row[1] != rid:
                    continue
                row[1] = alias
                if table in ("Branch", "RepoSize"):
                    require(row[3] == head, "统计或分支头不符")
                    row[3] = alias + "-head"
                elif table == "VirtualRepo":
                    row[2], row[4] = "work", "nested-head"
                elif table == "RepoInfo":
                    row[3] = "ctime"
    require(len(rows["RepoUserToken"]) == len(rows["RepoTokenPeerInfo"]) == 2, "设备登记数不符")
    for name, device in first["sync"]["desktops"].items():
        grant = device["grant_sha256"]
        token, = [row for row in stable["RepoUserToken"] if row[3] == grant]
        peer = target(stable, "RepoTokenPeerInfo", grant)
        require(token[1:3] == ["work", inputs.OWNER] and peer[2:5] == [device["device"], "127.0.0.1", "owner"],
                "设备登记与桌面不符")
        sql.in_window(peer[5], first["window"])
        peer[5] = "sync_time"
        token[3] = peer[1] = name
    return api.digest([stable, rest, counters])
