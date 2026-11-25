#!/usr/bin/env python3
"""Compare read RPCs on identical C and Go fixture copies."""

import argparse
import json
from pathlib import Path

from pysearpc import SearpcError, searpc_func
from pysearpc.client import SearpcObjEncoder
from seafile import ServerThreadedRpcClient


class CompatClient(ServerThreadedRpcClient):
    @searpc_func("int", ["string"])
    def get_repo_status(repo_id):
        pass

    @searpc_func("int", ["string"])
    def get_repo_history_limit(repo_id):
        pass


def calls(fixtures: Path):
    repos = json.loads((fixtures / "repos.json").read_text(encoding="utf-8"))
    by_name = {repo["name"]: repo for repo in repos}
    for name in ("plain-repo", "docs", "enc-repo"):
        repo = by_name[name]
        repo_id, head = repo["repo_id"], repo["head_commit_id"]
        yield ("seafile_get_repo", repo_id)
        yield ("seafile_get_commit", repo_id, 1, head)
        yield ("seafile_list_dir_by_path", repo_id, head, "/")

    plain = by_name["plain-repo"]
    repo_id, head = plain["repo_id"], plain["head_commit_id"]
    unknown_commit = "0" * 40
    unknown_repo = "00000000-0000-0000-0000-000000000000"
    yield ("seafile_get_repo", None)
    yield ("seafile_get_repo", "invalid")
    yield ("seafile_get_repo", unknown_repo)
    yield ("seafile_get_commit", repo_id, 1, unknown_commit)
    yield ("seafile_get_commit", repo_id, 1, "invalid")
    yield ("seafile_list_dir_by_path", repo_id, head, "/docs/empty-dir/")
    yield ("seafile_list_dir_by_path", repo_id, head, "/docs/missing")
    yield ("seafile_list_dir_by_path", repo_id, unknown_commit, "/")
    yield ("seafile_list_dir_by_path", repo_id, head, None)
    yield ("seafile_get_file_id_by_path", repo_id, "docs//big-40mb.bin/")
    yield ("seafile_get_file_id_by_path", repo_id, "/中文报告 2026.txt")
    yield ("seafile_get_file_id_by_path", repo_id, "/docs/sub/empty.txt")
    yield ("seafile_get_file_id_by_path", repo_id, "/docs/missing")
    yield ("seafile_get_file_id_by_path", repo_id, "/docs")
    yield ("seafile_get_file_id_by_path", unknown_repo, "/")

    yield ("seafile_get_repo_owner", repo_id)
    yield ("seafile_get_repo_owner", by_name["docs"]["repo_id"])
    yield ("seafile_get_repo_owner", unknown_repo)
    yield ("seafile_get_repo_owner", None)
    yield ("seafile_is_repo_owner", plain["owner"], repo_id)
    yield ("seafile_is_repo_owner", plain["owner"].upper(), repo_id)
    yield ("seafile_is_repo_owner", plain["owner"], "invalid")
    for name in ("plain-repo", "docs", "enc-repo"):
        yield ("get_repo_status", by_name[name]["repo_id"])
        yield ("get_repo_history_limit", by_name[name]["repo_id"])
    yield ("get_repo_status", "invalid")
    yield ("get_repo_status", unknown_repo)
    yield ("get_repo_history_limit", "invalid")
    yield ("get_repo_history_limit", unknown_repo)


def normalized_response(value):
    return json.dumps(value, cls=SearpcObjEncoder, ensure_ascii=False, sort_keys=True)


def typed_response(client, method, args):
    try:
        return {"ret": getattr(client, method)(*args)}
    except SearpcError as error:
        return {"error": str(error)}


def main() -> int:
    parser = argparse.ArgumentParser(description="对拍 C 和 Go 的只读 Searpc")
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("c_socket")
    parser.add_argument("go_socket")
    args = parser.parse_args()
    if not args.c_socket or not args.go_socket:
        parser.error("需要 C_RPC_SOCKET 和 GO_RPC_SOCKET")
    c_socket, go_socket = Path(args.c_socket).resolve(), Path(args.go_socket).resolve()
    if c_socket == go_socket:
        parser.error("两个服务必须使用不同的 socket")
    c_client, go_client = map(CompatClient, (str(c_socket), str(go_socket)))
    checked = 0
    for method, *params in calls(args.fixtures):
        request = json.dumps([method, *params])
        c_result = json.loads(c_client.call_remote_func_sync(request))
        go_result = json.loads(go_client.call_remote_func_sync(request))
        if checked < 9 and (not c_result.get("ret") or "err_code" in c_result):
            raise SystemExit(f"{method} 未从 C 基线读到预期样本")
        if normalized_response(c_result) != normalized_response(go_result):
            different = sorted(key for key in c_result.keys() | go_result.keys()
                               if key not in c_result or key not in go_result
                               or normalized_response(c_result[key]) != normalized_response(go_result[key]))
            raise SystemExit(f"{method} 原始响应不一致，字段 {', '.join(different)}")
        c_typed = normalized_response(typed_response(c_client, method, params))
        go_typed = normalized_response(typed_response(go_client, method, params))
        if c_typed != go_typed:
            raise SystemExit(f"{method} Python 客户端结果不一致")
        checked += 1
    print(f"C／Go Searpc 对拍通过，共 {checked} 个场景")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
