"""逐次核对同步写入及主键，归一化之前检查签发引用和设备时间。"""

from copy import deepcopy
import hashlib
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
# 独立运行命名空间，扩充本次回放比较的表，不影响回收站或其它场景。
sql = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_rows.py")))
require, target, cc = sql.require, sql.target, sql.first.share.cc
USERS, PEERS = "RepoUserToken", "RepoTokenPeerInfo"
sql.first.TABLES.update({USERS: "token,repo_id,email", "UserQuota": "user,quota",
                         "SeafileConf": "cfg_group,cfg_key,value,property"})


def sqlite_queries():
    queries = sql.first.sqlite_queries()
    for table in (USERS, PEERS):
        queries[table] = queries[table].replace("rowid,token,", "rowid,fingerprint(token),")
    return queries


def fingerprint_rows(rows):
    for table in (USERS, PEERS):
        for entry in rows[table]:
            if entry[1] is not None:
                entry[1] = hashlib.sha256(entry[1].encode()).hexdigest()
    return rows


def normalize(rows, issued):
    aliases = {value: key for key, value in issued.items()}
    require(len(aliases) == len(issued), "重复签发")
    for table in (USERS, PEERS):
        for entry in rows[table]:
            if table == PEERS and entry[1] is None:
                continue  # 只有 authorization-device 会生成该行，按下方完整预期逐列比对。
            require(entry[1] in aliases, "未由本副本签发的令牌")
            entry[1] = aliases[entry[1]]
    return rows


def stable(rows):
    copy = deepcopy(rows)
    for peer in copy[PEERS]:
        peer[5] = 0
    return copy


def project(rows, symbols, step):
    """v7 的冻结查询只取完整已核对行中的相应列，令牌保持原别名。"""
    checks = {}
    for key, query in step.get("inspect", {}).items():
        args = query["params"]
        if key == "token":
            checks[key] = [[rid, user, "$" + alias] if len(args) == 2 else [user]
                           for _, alias, rid, user in rows[USERS] if "$" + alias == args[-1]]
        elif key == "peer":
            checks[key] = [[r[2], r[4], r[6]] for r in rows[PEERS] if "$" + r[1] == args[0]]
        elif key == "head":
            checks[key] = [["$head"] for r in rows["Branch"]
                           if r[1:3] == cc.substitute(args, symbols) and r[3] == symbols["head"]]
        elif key == "grant":
            checks[key] = [[r[4]] for r in rows["SharedRepo"] if [r[1], r[3]] == cc.substitute(args, symbols)]
        elif key == "quota":
            checks[key] = [[r[2]] for r in rows["UserQuota"] if r[1:2] == cc.substitute(args, symbols)]
        else:
            raise ValueError("未知冻结 SQL 检查")
    return checks


class State:
    def __init__(self, api, root, db, symbols):
        self.rows, self.other, self.counters = sql.stopped(api, root, db)
        require(not self.rows[USERS] and not self.rows[PEERS], "同步测试副本已有设备或令牌")
        self.heads = {row[1]: row[3] for row in self.rows["Branch"] if row[2] == "master"}
        self.views = {row[1]: row[2:4] for row in self.rows["VirtualRepo"]}
        self.symbols = {**symbols, **{k + "_head": self.heads[v] for k, v in symbols.items() if v in self.heads}}
        if "repo_head" in self.symbols:
            self.symbols["head"] = self.symbols["repo_head"]

    def device(self, step, record, observed):
        http = cc.substitute(step["http"]["query"], self.symbols)
        alias = (None if step["name"] == "authorization-device"
                 else step["http"]["headers"]["Seafile-Repo-Token"][1:])
        row, = [r for r in observed[PEERS] if r[1] == alias]
        stamp = record["sync_time"] = sql.in_window(row[5], record["window"])
        if step["name"] == "update-device":
            # 原版仅刷新 IP、时间与版本，不改首次登记的设备标识和名称。
            peer, = self.rows[PEERS]
            require(stamp > peer[5], "设备同步时间未更新")
            peer[3], peer[5], peer[6] = "192.0.2.19", stamp, http["client_ver"]
        else:
            sql.insert(self.rows, self.counters, PEERS, alias, http["client_id"], "127.0.0.1",
                       http["client_name"], stamp, http["client_ver"])

    def apply(self, step, http, observed):
        rows, keys = self.rows, self.counters
        name = step["name"]
        method, *args = cc.substitute(step.get("rpc", [None]), self.symbols)
        if method == "seafile_generate_repo_token":
            sql.insert(rows, keys, USERS, step["capture"], *args)
        elif method == "seafile_delete_repo_tokens_by_peer_id":
            user, device = args
            remove = {r[1] for r in rows[USERS] if r[3] == user} & {r[1] for r in rows[PEERS] if r[2] == device}
            for table in (USERS, PEERS):
                sql.remove(rows, table, remove)
        elif method == "seafile_add_share":
            sql.insert(rows, keys, "SharedRepo", *args)
        elif method == "seafile_remove_share":
            rows["SharedRepo"] = [r for r in rows["SharedRepo"] if r[1:4] != args]
        elif method == "set_repo_status":
            for rid in (args[0], *(k for k, v in self.views.items() if v[0] == args[0])):
                target(rows, "RepoInfo", rid)[7] = args[1]
        elif method == "set_user_quota":
            sql.insert(rows, keys, "UserQuota", *args)
            rows["UserQuota"] = rows["UserQuota"][-1:]
        elif method == "set_server_config_string":
            sql.insert(rows, keys, "SeafileConf", *args, 0)
        elif name in ("register-reader-device", "new-device", "update-device", "authorization-device"):
            self.device(step, http[name], observed)

    def check(self, api, batch, cases, observed, http):
        for step, case in zip(batch, cases, strict=True):
            self.apply(step, http, observed)
            if step.get("inspect"):
                result = project(self.rows, self.symbols, step)
                case["inspect"] = api.digest(result)
                case["historical_match"] &= result == step["history"]["sqlite"]
        changed = [table for table in self.rows if observed.get(table) != self.rows[table]]
        require(observed == self.rows, f"{batch[-1]['name']} 实际行或主键不符 {changed}")
        cases[-1]["rows_sha256"] = api.digest(stable(observed))

    def export(self, api, root, db, issued, storage):
        rows, other, keys = sql.stopped(api, root, db)
        normalize(fingerprint_rows(rows), issued)
        require((rows, other, keys) == (self.rows, self.other, self.counters), "停服后行、主键或模式不符")
        require(sql.first.share.data.storage(api, root) == storage, "提交、目录或其它对象发生变化")
        return {"rows_sha256": api.digest(stable(rows)), "other_sha256": other, "counters_sha256": api.digest(keys),
                "storage_sha256": storage["sha256"], "tokens": len(rows[USERS]), "peers": len(rows[PEERS])}
