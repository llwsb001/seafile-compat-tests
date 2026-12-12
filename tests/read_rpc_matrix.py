"""在锁定的 Linux 客户端容器中，复用一个 Unix socket 回放只读 Searpc。"""

import hashlib
import json
import os
from pathlib import Path
import socket
import struct
import sys


SERVICE = "seafserv-threaded-rpcserver"
CLIENT = "/opt/c-src/python/seafile/rpcclient.py"
MISSING = "00000000-0000-0000-0000-000000000000"
ZERO = "0" * 40
ABSENT = "f" * 40
BIG = "/docs/big-40mb.bin"
EMPTY = "/docs/sub/empty.txt"
CHINESE = "/中文报告 2026.txt"
NO_PATH = "/docs/missing"


def core(repos, owner):
    plain = repos["plain"]
    rid, head = plain["repo_id"], plain["head"]
    for role in ("plain", "virtual", "encrypted"):
        repo = repos[role]
        key, oid = repo["repo_id"], repo["head"]
        yield "seafile_get_repo", key
        yield "seafile_get_commit", key, 1, oid
        yield "seafile_list_dir_by_path", key, oid, "/"
    for key in (MISSING, "invalid", None):
        yield "seafile_get_repo", key
    for key, oid in ((rid, ZERO), (rid, "invalid"), (MISSING, head), ("invalid", head)):
        yield "seafile_get_commit", key, 1, oid
    for path in ("/docs", "/docs/empty-dir/", NO_PATH, BIG, None):
        yield "seafile_list_dir_by_path", rid, head, path
    yield "seafile_list_dir_by_path", rid, ZERO, "/"
    for path in (BIG, "docs//big-40mb.bin/", CHINESE, EMPTY, NO_PATH, "/docs", None):
        yield "seafile_get_file_id_by_path", rid, path
    yield "seafile_get_file_id_by_path", repos["virtual"]["repo_id"], "/big-40mb.bin"
    yield "seafile_get_file_id_by_path", repos["encrypted"]["repo_id"], "/secret/secret.txt"
    yield "seafile_get_file_id_by_path", MISSING, "/"
    for method in ("seafile_get_repo_owner", "seafile_server_repo_size", "seafile_branch_gets",
                   "get_repo_status", "get_repo_history_limit"):
        for key in (rid, repos["virtual"]["repo_id"], repos["encrypted"]["repo_id"], MISSING, "invalid"):
            yield method, key
    yield "seafile_get_repo_owner", None
    yield "seafile_server_repo_size", "x" * 36
    for email, key in ((owner, rid), (owner.upper(), rid), (owner, MISSING), (owner, "invalid")):
        yield "seafile_is_repo_owner", email, key
    for method in ("seafile_count_repos", "get_total_file_number", "get_total_storage",
                   "get_system_default_repo_id"):
        yield (method,)


def paths(repos, _owner):
    plain, view, encrypted = (repos[role] for role in ("plain", "virtual", "encrypted"))
    rid, head = plain["repo_id"], plain["head"]
    vid = view["repo_id"]
    big, docs = plain["entries"][BIG], plain["entries"]["/docs"]["id"]
    for name in ("normal.txt", "中文报告 2026.txt", "", ".", "..", "a/b", "file~", ".DS_Store",
                 "x" * 255, "x" * 256, "字" * 86):
        yield "seafile_is_valid_filename", rid, name
    for method, obj in (("seafile_list_dir", docs), ("seafile_list_file_blocks", big["id"])):
        for key, oid in ((rid, obj), (vid, obj), (rid, ZERO), (rid, ABSENT), (rid, "invalid"),
                         (MISSING, obj), ("invalid", obj)):
            yield method, key, oid, 0, -1
        for start, limit in ((-1, 1), (1, 2), (2, 0), (99, 1)):
            yield method, rid, obj, start, limit
    yield "seafile_list_dir", rid, plain["root"], 0, -1
    secret = encrypted["entries"]["/secret/secret.txt"]["id"]
    yield "seafile_list_file_blocks", encrypted["repo_id"], secret, 0, -1
    for method, obj in (("seafile_get_file_size", big["id"]), ("seafile_get_dir_size", docs)):
        for key, oid in ((rid, obj), (rid, ZERO), (rid, ABSENT), (rid, "invalid"),
                         (MISSING, obj), ("invalid", obj), (vid, obj)):
            yield method, key, 1, oid
    yield "seafile_get_dir_size", rid, 1, plain["root"]
    yield "seafile_get_file_size", encrypted["repo_id"], 1, secret
    for method in ("seafile_get_dir_id_by_commit_and_path", "seafile_get_file_id_by_commit_and_path"):
        for path in ("/", "/docs", "docs//sub/", CHINESE, BIG, EMPTY, NO_PATH):
            yield method, rid, head, path
        yield method, rid, ZERO, "/docs"
        yield method, rid, "invalid", "/docs"
        yield method, "invalid", head, "/docs"
        yield method, vid, view["head"], "/big-40mb.bin"
    for method in ("seafile_get_dir_id_by_path", "seafile_get_dirent_by_path", "get_file_count_info_by_path"):
        for path in ("/", "/docs", "docs//sub/", "/docs/empty-dir", CHINESE, BIG, EMPTY, NO_PATH):
            yield method, rid, path
        yield method, vid, "/sub"
        yield method, MISSING, "/docs"
        yield method, "invalid", "/docs"
    first = big["blocks"][0]["id"]
    for key, ids in ((rid, []), (rid, [first]), (rid, [ABSENT, first, ZERO, ABSENT]),
                     (vid, [first]), (MISSING, [])):
        yield "seafile_check_repo_blocks_missing", key, json.dumps(ids)
    yield "seafile_check_repo_blocks_missing", rid, "invalid"
    for query in ("中文", ".txt", "BIG", "empty", "no-such-file"):
        yield "search_files", rid, query
    yield "search_files", "invalid", "txt"
    for path in ("/", "/docs", "/docs/sub", NO_PATH):
        yield "search_files_by_path", rid, path, "txt"
    yield "search_files_by_path", vid, "/", "big"
    yield "search_files_by_path", "invalid", "/", "txt"


def lists(repos, owner):
    rid = repos["plain"]["repo_id"]
    vid = repos["virtual"]["repo_id"]
    other = "other@example.test"
    for prefix in (rid[:8], rid, "no-such-prefix", None):
        yield "seafile_get_repos_by_id_prefix", prefix, 0, 10
    yield "seafile_get_repos_by_id_prefix", "", 1, 1
    for args in ((-1, -1, None, 0), (-1, -1, "size", 1), (0, 1, "file_count", 0),
                 (1, 2, "size", 1), (999, 1, None, 0), (0, 0, "unknown", 1)):
        yield "seafile_get_repo_list", *args
    yield ("seafile_get_orphan_repo_list",)
    for user in (owner, owner.upper(), other):
        yield "seafile_list_owned_repos", user, 0, -1, -1
        yield "get_virtual_repos_by_owner", user
        yield "get_trash_repos_by_owner", user
    yield "seafile_list_owned_repos", owner, 1, 0, 1
    yield "seafile_list_owned_repos", owner, 0, 999, 1
    for name in ("repo", "PLAIN", "docs", "no-such-library", ""):
        yield "seafile_search_repos_by_name", name
    for key in (rid, vid, MISSING, "invalid"):
        yield "seafile_repo_query_access_property", key
        yield "get_trash_repo_owner", key
    for key, path in ((rid, "/docs"), (rid, "docs/"), (rid, NO_PATH), (MISSING, "/docs")):
        yield "get_virtual_repo", key, path, owner
    yield "get_virtual_repo", rid, "/docs", other
    for key, path, user, org in ((rid, BIG, owner, 0), (vid, "/big-40mb.bin", owner, 0),
                                 (rid, "/docs", other, 1), ("invalid", "/", owner, 0)):
        yield "convert_repo_path", key, path, user, org
    for start, limit in ((-1, -1), (0, 2), (999, 1)):
        yield "get_trash_repo_list", start, limit


def history(repos, _owner):
    plain, view = repos["plain"], repos["virtual"]
    rid, head = plain["repo_id"], plain["head"]
    for key, offset, limit in ((rid, 0, -1), (rid, -1, 1), (rid, 1, 3), (rid, 999, 1),
                               (view["repo_id"], 0, 2), (MISSING, 0, 1), ("invalid", 0, 1)):
        yield "seafile_get_commit_list", key, offset, limit
    # 原 Python 装饰器不校验参数个数。实测 C 注册的完整签名和 Python 声明的参数数目。
    for old, new, fold in (("", head, 0), ("", head, 1), (head, head, 0), (ZERO, head, 0),
                           ("invalid", head, 1)):
        yield "seafile_diff", rid, old, new, fold
    yield "seafile_diff", rid, "", head
    for path in (BIG, EMPTY, CHINESE, NO_PATH):
        yield "seafile_list_file_revisions", rid, head, path, 10
    yield "seafile_list_file_revisions", rid, None, BIG, 1
    yield "seafile_list_file_revisions", "invalid", head, BIG, 1
    for path, limit in (("/", 1), ("/docs", 100), ("/docs/empty-dir", 1), (NO_PATH, 1)):
        yield "seafile_calc_files_last_modified", rid, path, limit
    yield "seafile_calc_files_last_modified", rid, "/docs"
    yield "seafile_calc_files_last_modified", "invalid", "/", 1
    for key, path, limit in ((rid, "/", 100), (rid, "/docs", 1), (rid, NO_PATH, 2),
                             ("invalid", "/", 1), (MISSING, "/", 1)):
        yield "get_deleted", key, 0, path, None, limit


GROUPS = {"core": core, "paths": paths, "lists": lists, "history": history}
METHOD_COUNTS = {"core": 14, "paths": 13, "lists": 12, "history": 5}
OBJECT_LISTS = {
    "seafile_list_dir_by_path", "seafile_branch_gets", "seafile_list_dir", "search_files",
    "search_files_by_path", "seafile_get_repos_by_id_prefix", "seafile_get_repo_list",
    "seafile_get_orphan_repo_list", "seafile_list_owned_repos", "get_virtual_repos_by_owner",
    "get_trash_repos_by_owner", "seafile_search_repos_by_name", "get_trash_repo_list",
    "seafile_get_commit_list", "seafile_diff", "seafile_list_file_revisions",
    "seafile_calc_files_last_modified", "get_deleted",
}


class MatrixError(ValueError):
    """只使用无业务数据的固定诊断。"""


def require(condition, message):
    if not condition:
        raise MatrixError(message)


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def select(payload):
    groups = payload.get("groups", list(GROUPS))
    require(isinstance(groups, list) and groups and all(isinstance(g, str) and g in GROUPS for g in groups)
            and len(set(groups)) == len(groups), "分组必须为非空且无重复的已知组名列表")
    require(type(payload["pid"]) is int and payload["pid"] > 0, "缺少正整数进程号")
    repos, owner = payload["repos"], payload["owner"]
    require(isinstance(owner, str) and owner and owner.upper() != owner, "拥有者大小写场景无效")
    require(len({repos[k]["repo_id"] for k in ("plain", "virtual", "encrypted")} | {MISSING}) == 4,
            "需要三个不同的业务库")
    require(repos["virtual"]["store_id"] == repos["plain"]["repo_id"]
            and repos["virtual"]["root"] == repos["plain"]["entries"]["/docs"]["id"]
            and repos["plain"]["entries"][EMPTY]["id"] == ZERO
            and len(repos["plain"]["entries"][BIG]["blocks"]) == 5, "三库清单与 v1 场景不符")
    selected = {}
    methods = set()
    for group in groups:
        requests = list(GROUPS[group](repos, owner))
        names = {request[0] for request in requests}
        require(len(set(requests)) == len(requests), "分组内出现重复请求")
        require(len(names) == METHOD_COUNTS[group] and not names & methods, "方法数或分组不符")
        methods.update(names)
        selected[group] = requests
    return selected


def client_for(pid):
    from pysearpc import SearpcError
    from pysearpc.client import SearpcObjEncoder
    from seafile import ServerThreadedRpcClient, rpcclient

    class RecordingClient(ServerThreadedRpcClient):
        calls = 0
        peer = None

        def _create_transport(self):
            require(self.peer is None, "未复用首条连接")
            transport = super()._create_transport()
            transport.pipe.settimeout(10)
            cred = transport.pipe.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            self.peer = struct.unpack("=3i", cred)[0]
            require(self.peer == pid, "RPC 实际进程与指定进程不同")
            return transport

        def call_remote_func_sync(self, request):
            self.calls += 1
            self.request = json.loads(request)
            self.response = super().call_remote_func_sync(request)
            return self.response

        def read(self, request):
            start = self.calls
            raw = self.call_remote_func_sync(json.dumps(request))
            try:
                typed = {"ret": getattr(self, request[0])(*request[1:])}
            except SearpcError as error:
                typed = {"error": str(error)}
            require(self.calls == start + 2 and canonical(self.request) == canonical(request),
                    "原客户端请求不符")
            require(self.response == raw, "直接调用与原客户端收到的响应字节不同")
            return raw, json.loads(json.dumps(typed, cls=SearpcObjEncoder))

    require(rpcclient.__file__ == CLIENT, "原版客户端路径不符")
    pipe = Path(os.environ["SEAFILE_DATA_DIR"]) / "seafile.sock"
    client = RecordingClient(str(pipe))
    require(client.service_name == SERVICE, "原版服务名不符")
    return client


def expected_decoded(method, raw):
    if "err_code" in raw:
        return {"error": raw["err_msg"]}

    def attributes(obj):
        return {key.replace("-", "_"): value for key, value in obj.items()}

    value = raw["ret"]
    # 原客户端将空 objlist 解码为 []，GObject 属性名中的连字符改成下划线。
    if method in OBJECT_LISTS:
        require(value is None or isinstance(value, list), "对象列表格式错误")
        value = [attributes(item) for item in value or []]
    elif isinstance(value, dict):
        value = attributes(value)
    return {"ret": value}


def collect(selected, client):
    # 只保留方法名和摘要。对象字段、拥有者和响应原文仅在容器内参与比较。
    cases, summary = [], {}
    for group, requests in selected.items():
        errors = 0
        for index, request in enumerate(requests, 1):
            try:
                text, decoded = client.read(request)
                raw = json.loads(text)
                require(isinstance(raw, dict) and set(raw) in ({"ret"}, {"ret", "err_code", "err_msg"}),
                        "未取得完整的已注册方法响应")
                if "err_code" in raw:
                    require(type(raw["err_code"]) is int and isinstance(raw["err_msg"], str),
                            "原始错误格式不符")
                    errors += 1
                require(canonical(decoded) == canonical(expected_decoded(request[0], raw)),
                        "原客户端解码与收到的响应不符")
                cases.append({
                    "group": group, "method": request[0], "request_sha256": sha(canonical(request)),
                    "raw_sha256": sha(text), "json_sha256": sha(canonical(raw)),
                    "decoded_sha256": sha(canonical(decoded)),
                })
            except Exception as exc:
                reason = str(exc) if isinstance(exc, MatrixError) else type(exc).__name__
                raise MatrixError(f"{group} 第 {index} 例 {request[0]} 失败，{reason}") from None
        summary[group] = {"methods": METHOD_COUNTS[group], "cases": len(requests), "errors": errors}
    require(cases and client.peer is not None and client.calls == 2 * len(cases), "调用次数不符")
    return {"service": SERVICE, "connections": 1, "calls": client.calls, "groups": summary, "cases": cases}


def main():
    try:
        payload = json.load(sys.stdin)
        selected = select(payload)
        report = collect(selected, client_for(payload["pid"]))
    except Exception as exc:
        reason = str(exc) if isinstance(exc, MatrixError) else type(exc).__name__
        sys.exit(f"只读 Searpc 对拍采集失败，{reason}")
    print(canonical(report))


if __name__ == "__main__":
    main()
