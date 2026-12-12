"""用同后端的两份锁定原版 C 回放 v5 同步令牌，另可对照一份候选。"""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import runpy
import shutil
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
share = SimpleNamespace(**runpy.run_path(str(HERE / "share_read_fixture.py")))
probe = SimpleNamespace(**runpy.run_path(str(HERE / "sync_token_probe.py")))
cc, data, require = share.cc, share.data, share.require
REVISION, PHASES = share.REVISION, share.PHASES
V5 = "9628e3deabf66c4ae3701df6f570e94f420952f4c143cf04597cf3d127e22488"
PEER = "issue-list-restart-and-revoke-peer"
REVOKE = "c-sqlite-revocation-differences"
ISSUE, BY_REPO, BY_USER = probe.ISSUE, probe.BY_REPO, probe.BY_USER
SINGLE = "seafile_delete_repo_token"
DEVICE = "seafile_delete_repo_tokens_by_peer_id"
ACCOUNT = "delete_repo_tokens_by_email"
USERS, DEVICES = probe.TABLES
ERRORS = {
    "owner-cannot-revoke-another-user-token": 500, "reject-invalid-peer": 503, "null-argument": 503,
    "bad-issue-repo": 503, "bad-revoke-repo": 503, "bad-list-repo": 503,
    "null-list-user": 503, "null-revoke-user": 503,
}
# 原版多表删除在 SQLite 返回错误。MySQL 成功时只删除有设备记录的令牌。
MULTI_DELETE = {
    "C-single-revoke-rejects-sqlite-multi-table-delete": ("seed", 500),
    "C-account-revoke-rejects-sqlite-multi-table-delete": ("seed", 504),
    "revoke-paired-by-email": ("linked", 504), "retry-by-email": ("linked", 504),
}


def profiles():
    frozen = cc.frozen("v5/sync-tokens.json", V5)["profiles"]
    require(set(frozen) == {PEER, REVOKE}, "冻结场景缺失")
    selected = {}
    for name, item in frozen.items():
        require(item["snapshot"] == "permissions", "需要 v2 授权快照")
        symbols = item["symbols"]
        # 历史的 management、c_only、raw_only 标记不限制原版客户端和候选。
        # 逐步读取两张完整业务表，覆盖冻结的 SQLite GLOB、计数和关联查询。
        spec = {"seed": cc.substitute(item["seed"], symbols)}
        for phase in PHASES:
            spec[phase] = [cc.substitute({k: step[k] for k in ("name", "request", "capture") if k in step},
                                         symbols) for step in item.get(phase, [])]
        selected[name] = spec

    sym = frozen[PEER]["symbols"]
    repo, owner, fresh, reader = (sym[k] for k in ("repo", "owner", "fresh_repo", "legacy_user"))
    peer, revoke = selected[PEER], selected[REVOKE]
    case = share.case
    peer["steps"] += [
        case("bad-issue-repo", [ISSUE, "bad", owner]),
        case("bad-revoke-repo", [SINGLE, "bad", sym["legacy"], reader]),
        case("bad-list-repo", [BY_REPO, "bad"]),
        case("null-list-user", [BY_USER, None]),
        case("null-revoke-user", [ACCOUNT, None]),
        case("keep-unpaired", [ACCOUNT, owner]),
    ]

    # MySQL 的原始单条撤销会先清空该用户。独立用户同时有一条配对记录和一条未配对记录。
    member = "member@example.test"
    synthetic = hashlib.sha256(b"v5 fixture linked account").hexdigest()[:40]
    user, device = revoke["seed"]
    revoke["seed"] += [
        {**user, "params": [share.ORIGIN, member, synthetic]},
        {**device, "params": [synthetic, sym["peer"]]},
    ]
    revoke["steps"] += [
        case("issue-unpaired", [ISSUE, fresh, member], capture="fresh"),
        case("both-before-revoke", [BY_USER, member]),
        case("revoke-paired-by-email", [ACCOUNT, member]),
        case("retry-by-email", [ACCOUNT, member]),
        case("after-account-revoke", [BY_USER, member]),
    ]
    for phase in ("after_restart", "after_c_handoff"):
        revoke[phase] = [case(phase + "-single", [BY_USER, reader]), case(phase + "-account", [BY_USER, member])]
    for spec, user in ((peer, owner), (revoke, member)):
        spec["after_c_handoff"].append(case("c-continues", [ISSUE, share.NEAR, owner], capture="continued"))
        spec["verify"] = [case("c-verified", [BY_REPO, share.NEAR]),
                          case("previous-issue-survives", [BY_REPO, fresh]),
                          case("final-account", [BY_USER, user])]
    return selected


def seed_state(spec):
    """按冻结种子的实际插入顺序核对两张表的主键、关联和缺省 NULL。"""
    entries = spec["seed"]
    aliases, rows = {}, {USERS: [], DEVICES: []}
    for key, (user, device) in enumerate(zip(entries[::2], entries[1::2], strict=True), 1):
        label = ("seed", "linked")[key - 1]
        repo, email, token = user["params"]
        linked, *fields = device["params"]
        require(token == linked and probe.fingerprint(token) not in aliases, "初始令牌关联重复或不符")
        aliases[probe.fingerprint(token)] = label
        rows[USERS].append([key, label, repo, email])
        rows[DEVICES].append([key, label, *fields, *([None] * (5 - len(fields)))])
    return aliases, rows


def mysql_rows(db):
    """只取令牌摘要。JSON_ARRAY 保留两个主键、SQL NULL、数值和字符串的区别。"""
    sql = [f"SELECT '{table}',HEX(JSON_ARRAY(id,SHA2(token,256),{fields})) FROM {table} ORDER BY id"
           for table, fields in probe.TABLES.items()]
    result = {table: [] for table in probe.TABLES}
    for line in db.query(";".join(sql)).splitlines():
        table, encoded = line.split("\t")
        result[table].append(json.loads(bytes.fromhex(encoded)))
    return result


def normalized_rows(rows, aliases):
    require(set(rows) == set(probe.TABLES), "缺少同步令牌业务表")
    result = {}
    for table, entries in rows.items():
        result[table] = []
        for key, digest, *fields in entries:
            require(digest in aliases, "数据库令牌未在本副本签发或造数")
            result[table].append([key, aliases[digest], *fields])
    return result


def stopped_state(api, root, db, aliases):
    """停服后再查两张表，并对其余业务行及对象独立取摘要。"""
    other = hashlib.sha256()
    if db is not None:
        rows = mysql_rows(db)
        excluded = tuple(f"INSERT INTO `{table}` ".encode() for table in probe.TABLES)
        for line in db.snapshot().splitlines():
            if line.startswith(b"INSERT INTO ") and not line.startswith(excluded):
                other.update(line + b"\n")
    else:
        rows = probe.sqlite_rows(root / data.PATHS["seafile.db"])
        excluded = tuple(f'INSERT INTO "{table}" ' for table in probe.TABLES)
        for path in sorted(data.PATHS.values()):
            other.update(path.encode())
            with closing(sqlite3.connect((root / path).as_uri() + "?mode=ro", uri=True)) as conn:
                for statement in conn.iterdump():
                    if statement.startswith("INSERT INTO ") and not statement.startswith(excluded):
                        other.update(statement.encode() + b"\n")
    return normalized_rows(rows, aliases), other.hexdigest(), data.storage(api, root)


def check_step(backend, step, case, before, after):
    """显式确认签发、列表引用和撤销效果。其余状态一律不变。"""
    method, *args = step["request"]
    name = step["name"]
    status, error = case["status"], case["error"]
    require(case["method"] == method, f"{name} 方法不符")
    remove, sqlite_error = MULTI_DELETE.get(name, (None, None))
    expected_error = ERRORS.get(name, sqlite_error if backend == "sqlite" else None)
    require(error == expected_error, f"{name} 错误码不符")
    expected = before
    labels = []
    if "capture" in step:
        labels = [step["capture"]]
        require(status is None and len(after[USERS]) == len(before[USERS]) + 1, f"{name} 新令牌未写入")
        expected = {**before, USERS: [*before[USERS], [after[USERS][-1][0], labels[0], *args]]}
    elif method in (BY_REPO, BY_USER) and error is None:
        index = 2 if method == BY_REPO else 3
        labels = [row[1] for row in before[USERS] if row[index] == args[0]]
    elif method in (SINGLE, ACCOUNT, DEVICE):
        require(status == (-1 if error else 0), f"{name} 撤销返回值不符")
        if name == "revoke-device-removes-user-and-peer":
            remove = "seed"
        if remove and not error:
            expected = {table: [row for row in entries if row[1] != remove] for table, entries in before.items()}
    # 成员集合按业务行核对。列表的原始次序仍由原帧和解码摘要逐份比较。
    require(sorted(case["tokens"]) == sorted(labels), f"{name} 实际引用与业务行不符")
    require(after == expected, f"{name} 即时业务行不符")


def execute(api, server, db, steps, aliases, rows):
    cc.connect(api, server)
    api.docker("cp", HERE / "ccnet_probe.py", f"{server.container_id}:/tmp/ccnet_probe.py")
    cases = []
    for step in steps:
        name = step["name"]
        result = server.run(HERE / "sync_token_probe.py", {
            "pid": server.evidence["pid"], "step": step, "aliases": aliases, "sqlite": db is None,
        })
        case = result["case"]
        require(case["request"] == api.digest(step["request"]), f"{name} 实际请求不符")
        issued = result["issued"]
        require((issued is not None) == ("capture" in step), f"{name} 缺少或意外签发")
        if issued is not None:
            require(issued not in aliases and step["capture"] not in aliases.values(), f"{name} 重复签发")
            aliases[issued] = step["capture"]
        after = normalized_rows(mysql_rows(db) if db is not None else result["rows"], aliases)
        check_step("sqlite" if db is None else "mysql", step, case, rows, after)
        cases.append({"name": name, **case, "inspect": {k: api.digest(v) for k, v in after.items()},
                      "counts": [len(after[USERS]), len(after[DEVICES])]})
        rows = after
    return cases, rows


def run_profile(api, backend, root, db, spec, factory, programs, previous):
    with TemporaryDirectory(prefix="sync-token-copy-") as tmp:
        current = Path(tmp) / "input"
        shutil.copytree(root, current)
        cc.seed_rows(current, db, spec)
        aliases, seeded = seed_state(spec)
        rows, other, storage = stopped_state(api, current, db, aliases)
        require(rows == seeded, "业务造数不完整")
        result = {"processes": [], "cases": [], "input_sha256": api.digest([rows, other, storage])}
        if db is not None:
            result["mysql_uuid"] = db.query("SELECT @@server_uuid")
        for phase in PHASES:
            original = factory is None or phase in ("after_c_handoff", "verify")
            make = api.CServer if original else factory
            after = Path(tmp) / phase
            after.mkdir()
            with make(current, db, config_append="") as server:
                result["processes"].append(share.identify(api, server, backend, db, original, programs))
                cases, rows = execute(api, server, db, spec[phase], aliases, rows)
                result["cases"].extend({**case, "phase": phase} for case in cases)
                server.stop_and_export(after)
            require(stopped_state(api, after, db, aliases) == (rows, other, storage),
                    f"{phase} 停服后业务行或存储对象变化")
            current = after
        generated = {key for key, value in aliases.items() if value in ("fresh", "continued")}
        require(len(generated) == 2 and not generated.intersection(previous), "不同签发或副本复用了令牌")
        previous.update(generated)
        return result


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == REVISION and backend in ("sqlite", "mysql"), "基线提交或后端不符")
    plans = profiles()
    programs, previous = {}, set()
    runs = {name: [] for name in plans}
    with TemporaryDirectory(prefix="sync-token-frozen-") as tmp:
        root = Path(tmp)
        snapshot, source = data.prepare(api, backend, root, "granted", sql_dir)
        for factory in ([None, None] if candidate is None else [None, None, candidate]):
            with cc.sandbox(api, snapshot) as db:
                if db is not None:
                    require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) ==
                            source["mysql_image"], "MySQL 镜像不同")
                for name, spec in plans.items():
                    if db is not None:
                        db.restore(snapshot)
                    runs[name].append(run_profile(api, backend, root, db, spec, factory, programs, previous))
        reports = {}
        for name, copies in runs.items():
            digest = cc.compare(api, copies, {"backend": backend, "container": None})
            cases = copies[0]["cases"]
            reports[name] = {
                "sha256": digest, "cases": cases, "calls": len(cases),
                "writes": sum(case["method"] not in (BY_REPO, BY_USER) for case in cases),
                "instances": [{k: v for k, v in r.items() if k != "cases"} for r in copies],
            }
        return {
            "backend": backend, "candidate_checked": candidate is not None, "c_revision": REVISION,
            "client": share.CLIENT, "source": source, "programs": programs, "profiles": reports,
            "calls": sum(r["calls"] for r in reports.values()), "writes": sum(r["writes"] for r in reports.values()),
        }
