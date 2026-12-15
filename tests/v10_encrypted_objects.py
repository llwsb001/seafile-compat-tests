"""按 v10 操作重建密文引用、目录、提交和业务行。原始加密字段仅在内存比较。"""

from collections import Counter
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import re
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
data = SimpleNamespace(**runpy.run_path(str(HERE / "v10_encrypted_data.py")))
v1 = SimpleNamespace(**runpy.run_path(str(HERE / "first_file_objects.py")))
sql = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_rows.py")))
require = v1.require
DESCRIPTIONS = ("Created library", 'Added or modified "sealed.txt".\n', "Changed library password",
                'Added "after-password.txt".', "Changed library password hash algorithm", 'Added "c-continued.txt".')
LENGTHS = {"sealed.txt": [10485776, 983056], "after-password.txt": [48], "c-continued.txt": [64]}


def ciphertext(history, read, name, info):
    payload = data.FILES[name]
    require(info["sha256"] == sha256(payload).hexdigest()
            and [row["size"] for row in info["blocks"]] == LENGTHS[name], "加密文件明文或分块长度不符")
    ids = []
    for row in info["blocks"]:
        raw = read("blocks", row["id"])
        require(len(raw) == row["size"] and sha256(raw).hexdigest() == row["sha256"]
                and history.store("blocks", raw) == row["id"], "原始密文块发生改变")
        ids.append(row["id"])
    obj = {"block_ids": ids, "size": len(payload), "type": 1, "version": 1}
    require(history.store("fs", v1.fs_bytes(obj)) == info["id"], "加密文件 ID 或块序列不符")


def crypto(obj, previous, index):
    key = obj["key"]
    require(re.fullmatch("[0-9a-f]{96}", key) and (not previous or (key != previous["key"]) == (index == 2)),
            "包裹密钥未按改密步骤变化")
    result = dict(encrypted="true", enc_version=2)
    if index < 4:
        magic = obj["magic"]
        require(re.fullmatch("[0-9a-f]{64}", magic)
                and (not previous or (magic != previous["magic"]) == (index == 2)), "改密口令校验字段不符")
        result.update(magic=magic, key=key)
    else:
        digest = obj["pwd_hash"]
        require(re.fullmatch("[0-9a-f]{64}", digest)
                and (digest != previous["magic"] if index == 4 else digest == previous["pwd_hash"]),
                "迁移或续写后的口令摘要不符")
        result.update(key=key, pwd_hash=digest, pwd_hash_algo="pbkdf2_sha256", pwd_hash_params="2000")
    return result


def verify_storage(objects, root, other, report):
    repo, phases = report["repo"], report["phases"]
    history = v1.History(repo)
    files = list(phases.values())[-1]["files"]
    writes = [(oid, row["window"]) for row in phases.values() for oid in row["heads"]]
    require(len(writes) == (6 if "handoff" in phases else 5) and len(set(oid for oid, _ in writes)) == len(writes),
            "缺少已确认提交或提交重复")

    def read(kind, oid):
        return objects.object_data(root, repo, kind, oid)

    directory = v1.ZERO
    commits = []
    for index, (oid, window) in enumerate(writes):
        raw = read("commits", oid)
        obj = json.loads(raw)
        stamp = sql.in_window(obj["ctime"], window)
        if index in (1, 3, 5):
            name = list(data.FILES)[index // 2]
            info = files[name]
            ciphertext(history, read, name, info)
            entries = json.loads(read("fs", obj["root_id"]))["dirents"]
            entry, = (e for e in entries if e["name"] == name)
            mtime = sql.in_window(entry["mtime"], [window[0], stamp])
            history.entries.append(dict(id=info["id"], mode=0o100644, modifier=data.OWNER, mtime=mtime,
                                        name=name, size=len(data.FILES[name])))
            history.entries.sort(key=lambda e: e["name"], reverse=True)
            directory = history.directory(history.entries)
        desk = phases["write"]["desktops"][0]
        previous = history.commits[-1] if index else {}
        expected = {
            "commit_id": oid, "root_id": directory, "repo_id": repo, "creator_name": data.OWNER,
            "creator": desk["device"] if index == 1 else v1.ZERO, "description": DESCRIPTIONS[index],
            "ctime": stamp, "parent_id": previous.get("commit_id"), "second_parent_id": None,
            "repo_name": data.NAME, "repo_desc": "", "repo_category": None,
            **({"device_name": "owner", "client_version": "9.0.22"} if index == 1 else {}),
            **crypto(obj, previous, index), "no_local_history": 1, "version": 1,
        }
        require(raw == json.dumps(expected, ensure_ascii=False).encode() and history.store("commits", raw) == oid,
                f"第 {index + 1} 次发布的提交原文、父链或根目录不符")
        history.commits.append(expected)
        commits.append({k: expected[k] for k in ("commit_id", "description", "parent_id", "root_id", "ctime")})
    history.verify(root, other)
    return commits


PROTOCOL = ("GET", "protocol-version")
CLONE = (PROTOCOL, ("GET", "commit/HEAD"), ("GET", "download"), ("GET", "commit"), ("GET", "fs-id-list"))
RECLONE = CLONE + (("POST", "pack-fs"),) + (("GET", "block"),) * 3
UPLOAD = CLONE + (PROTOCOL, ("GET", "upload"), ("GET", "quota-check"), ("PUT", "commit"),
                  ("POST", "check-fs"), ("POST", "recv-fs"), ("POST", "check-blocks"),
                  ("PUT", "block"), ("PUT", "block"), ("PUT", "commit/HEAD"))
POLLS = (("GET", "commit/HEAD"), ("POST", "head-commits-multi"))


def request_counts(requests):
    # 诊断只输出固定路由名、方法、状态和计数，不回显端口、路径、查询参数或请求头。
    labels = {route for _, route in RECLONE + UPLOAD + POLLS}
    counts = Counter()
    for _, method, route, status in requests:
        verb = method if method in ("GET", "PUT", "POST") else "?"
        label = route if route in labels else "?"
        code = status if type(status) is int and 100 <= status <= 599 else "?"
        counts[f"{verb} {label} {code}"] += 1
    return ", ".join(f"{label} ×{number}" for label, number in counts.items())


def check_requests(actor, requests):
    calls = tuple((method, route) for _, method, route, _ in requests)
    valid = all(type(port) is int and 0 < port < 65536 and type(status) is int and status == 200
                for port, _, _, status in requests)
    if actor == "reader":
        # 克隆和三次读块必须完整。原桌面后续同步调度可能在退出前再次协商一次。
        valid = valid and calls in (RECLONE, RECLONE + (PROTOCOL,))
    else:
        # 上传设备在克隆后允许轮询，保留业务请求的顺序和数量。
        rest = tuple(call for call in calls[len(CLONE):] if call not in POLLS)
        valid = valid and calls[:len(CLONE)] + rest == UPLOAD
    if not valid:
        raise ValueError(f"{actor} 桌面请求顺序、数量或状态不符，{request_counts(requests)}")


def check_desktops(result, desktop_sha, device):
    original, fresh = result["desktops"]
    require(original["pid"] != fresh["pid"] and original["root"] != fresh["root"]
            and original["before"] == result["heads"][0] and original["after"] == result["heads"][1]
            and fresh["before"] == fresh["after"] == result["heads"][3], "两份桌面数据或分支不符")
    manifests = {name: sha256(payload).hexdigest() for name, payload in list(data.FILES.items())[:2]}
    for index, desk in enumerate((original, fresh)):
        actor = ("owner", "reader")[index]
        require(desk["sha256"] == desktop_sha and desk["device"] == device(actor)
                and desk["root"] == "/tmp/two-clients/" + actor and desk["port"] == 18081 + index
                and desk["files"] == (manifests if index else {"sealed.txt": manifests["sealed.txt"]}),
                "设备进程、身份或克隆内容不符")
        check_requests(actor, desk["requests"])


def check_sync(rows, result, repo):
    users, peers = rows["RepoUserToken"], rows["RepoTokenPeerInfo"]
    require(len(users) == 3 and len(peers) == 2 and len({row[3] for row in users}) == 3
            and all(row[1:3] == [repo, data.OWNER] for row in users), "迁移前同步记录归属或数量异常")
    for index, desk in enumerate(result["desktops"]):
        row = peers[index]
        stamp = sql.in_window(row[5], result["window"])
        actor = ("owner", "reader")[index]
        require(users[index + 1][3] == desk.pop("issued") == row[1] and row[2:] == [
            desk["device"], "127.0.0.1", actor, stamp, None], "同步记录与本次授权、桌面进程不符")


def check_database(initial, stopped, repo, commits, files):
    rows, rest, counters = deepcopy(initial)
    last = commits[-1]
    # 摘要迁移仅更新分支和 RepoInfo。RepoSize 仍指向最后一次改动文件的提交。
    stats_head = commits[3 if len(commits) == 5 else 5]["commit_id"]
    size = sum(len(data.FILES[name]) for name in files)
    for table, fields in {
        "Repo": [], "RepoHead": ["master"], "RepoOwner": [data.OWNER], "Branch": ["master", last["commit_id"]],
        "RepoInfo": [data.NAME, last["ctime"], 1, 1, data.OWNER, 0, None], "RepoSize": [size, stats_head],
        "RepoFileCount": [len(files)],
    }.items():
        sql.insert(rows, counters, table, repo, *fields)
    if counters:
        counters["LastGCID"] += 1
        counters["RepoUserToken"] += 3
        counters["RepoTokenPeerInfo"] += 2
    observed, other, keys = stopped
    changed = [k for k in rows if rows[k] != observed[k]]
    require(observed == rows, f"停服后业务行或主键不符 {changed}")
    require(rest == other and keys == counters, "停服后其它数据、模式或自增计数不符")
    return dict(head=stats_head, size=size, count=len(files))
