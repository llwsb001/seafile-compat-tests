"""仅在隔离的原版客户端容器中使用，宿主负责选择本次新建的测试实例。"""

import json
import secrets
import sys

import read_rpc_matrix as rpc
from read_rpc_matrix import require


def seed(client):
    ids = {}
    for key in ("deleted", "secret", "cache", "nullmod", "orphan"):
        trash = key in ("deleted", "secret")
        owner = "trash@local" if trash else key + "@local"
        password = secrets.token_hex(16) if key == "secret" else None
        rid = client.seafile_create_repo("list-" + key, "description", owner, password, 2, None, None)
        require(rid, "原版创建测试库失败")
        ids[key] = rid
        if trash:
            require(client.seafile_destroy_repo(rid) == 0, "原版删除测试库失败")
    trash_ids = {r.repo_id for r in client.get_trash_repo_list(-1, -1)}
    require({ids["deleted"], ids["secret"]} <= trash_ids, "回收站缺少真实条目")
    return ids


def lists(client, ids):
    results = {}

    def call(key, method, *args):
        text, decoded = client.read((method, *args))
        raw = json.loads(text)
        require(rpc.canonical(decoded) == rpc.canonical(rpc.expected_decoded(method, raw)),
                "原版客户端解码不符")
        require(key not in results, "重复用例")
        results[key] = {
            "method": method, "request": rpc.sha(rpc.canonical([method, *args])),
            "raw": rpc.sha(text), "decoded": rpc.sha(rpc.canonical(decoded)),
        }
        return raw["err_code"] if "err_code" in raw else raw["ret"]

    rid, vid = ids["plain"], ids["virtual"]
    trash = call("trash", "get_trash_repo_list", -1, -1)
    require(len(trash) == 2 and {item["encrypted"] for item in trash} == {True, False}, "回收站内容不符")
    require(call("page", "get_trash_repo_list", 0, 1) is None, "缺 head 的条目应在分页后跳过")
    require(len(call("offset", "get_trash_repo_list", 1, 1)) == 1, "回收站分页不符")
    require(call("owner", "get_trash_repo_owner", ids["secret"]) == "trash@local", "回收站所有者不符")
    require(len(call("mine", "get_trash_repos_by_owner", "trash@local")) == 2, "回收站过滤不符")
    call("upper", "get_trash_repos_by_owner", "TRASH@LOCAL")
    require(call("trash_error", "get_trash_repos_by_owner", None) == 503, "空所有者错误不符")
    require(call("web", "seafile_repo_query_access_property", rid) == "own", "访问属性不符")
    require(call("web_non_uuid", "seafile_repo_query_access_property", "x" * 36) == "private",
            "访问属性 ID 边界不符")
    require(call("web_null", "seafile_repo_query_access_property", None) == 503, "缺库 ID 错误不符")
    orphan = call("orphan", "seafile_get_orphan_repo_list")
    require(any(row["id"] == ids["orphan"] for row in orphan), "未列出无所有者的库")
    require(call("virtual", "get_virtual_repo", rid, "docs/", None)["repo-id"] == vid, "虚拟库路径不符")
    require(call("virtual_error", "get_virtual_repos_by_owner", None) == 503, "虚拟库所有者错误不符")
    view = call("by_owner", "get_virtual_repos_by_owner", "guest@local")[0]
    require(view["virtual-perm"] == "rw" and not view["is-original-owner"], "父群组权限不符")
    for i, (source, path, user, org, matched, group) in enumerate([
        (rid, "/docs/sub/a", "guest@local", 0, True, 101),
        (rid, "docs", "guest@local", 0, True, 101),
        (rid, "/docs-more", "guest@local", 0, False, None),
        (vid, "/sub", "guest@local", 1, True, 101),
        (rid, "/docs/中文", "direct@local", 0, True, None),
        (rid, "/docs/sub/a", "direct@local", 0, True, None),
        (rid, "/docs/sub/a", "direct@local", 1, True, None),
        (vid, "/", "direct@local", 0, True, None),
        (rid, "/docs/a\x1fb\x0bc\\u001d", "direct@local", 0, True, None),
        (rid, '/docs/quote"', "direct@local", 0, True, None),
    ]):
        value = call(f"convert_{i}", "convert_repo_path", source, path, user, org)
        require((value is not None) == matched, "分享路径匹配不符")
        if matched:
            parsed = json.loads(value)
            require(parsed.get("group_id") == group, "分享路径群组不符")
            if i == 5:
                require(parsed["path"] == "/a" and parsed["repo_id"] == ids["deep"], "未选最近的分享路径")
    for i, args in enumerate(((-1, -1, None, 0), (0, -1, "size", 1), (0, 5, "file_count", 1),
                              (-1, 2, "unknown", 1))):
        call(f"list_{i}", "seafile_get_repo_list", *args)
    call("pattern", "seafile_search_repos_by_name", "li_t%")
    call("search_null", "seafile_search_repos_by_name", None)
    call("all", "seafile_get_repos_by_id_prefix", "", -1, -1)
    call("prefix_page", "seafile_get_repos_by_id_prefix", "%", 1, 3)
    call("long", "seafile_get_repos_by_id_prefix", "x" * 37, 0, 10)
    require(call("excluded", "seafile_list_owned_repos", "bad@local", 0, -1, -1) is None, "未排除损坏库")
    require(call("included", "seafile_list_owned_repos", "bad@local", 1, -1, -1)[0]["is-corrupted"],
            "未标记损坏库")
    for key in ("cache", "nullmod"):
        for suffix in ("", "_repeat"):
            row = call(key + suffix, "seafile_list_owned_repos", key + "@local", 0, -1, -1)[0]
            require(row["id"] == ids[key] and row["name"] == "list-" + key
                    and row["last-modifier"] == key + "@local", "未从 head 恢复库摘要")
        require(results[key] == results[key + "_repeat"], "连续两次库摘要响应不一致")
    require(len(results) == 39 and client.calls == 78, "场景数量不符")
    return {"cases": results, "calls": client.calls}


def handoff(client, ids, prior):
    heads = {}
    for key in ("cache", "nullmod"):
        rid = ids[key]
        repo = client.seafile_get_repo(rid)
        require(repo and repo.name == "list-" + key and repo.head_cmmt_id == prior[key], "接管 head 不符")
        if key == "cache" and prior.get("write"):
            require(client.seafile_post_empty_file(rid, "/", "next.txt", key + "@local") == 0,
                    "原版接管后不能续写")
            repo = client.seafile_get_repo(rid)
            commit = client.seafile_get_commit(rid, 1, repo.head_cmmt_id)
            require(commit.parent_id == prior[key] and not commit.second_parent_id, "续写父链不符")
        if key == "cache":
            require(client.seafile_get_file_id_by_path(rid, "/next.txt") == rpc.ZERO, "未读回空文件")
        heads[key] = repo.head_cmmt_id
    return heads


def run(payload):
    client = rpc.client_for(payload["pid"])
    if payload["action"] == "seed":
        return seed(client)
    if payload["action"] == "lists":
        return lists(client, payload["ids"])
    if payload["action"] == "handoff":
        return handoff(client, payload["ids"], payload["prior"])
    raise ValueError("未知操作")


if __name__ == "__main__":
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        sys.exit(str(exc) if isinstance(exc, rpc.MatrixError) else type(exc).__name__)
    print(rpc.canonical(result))
