"""在同一进程预热内置 HTTP，再用原版客户端吊销，报告不含令牌。"""

from http.client import HTTPConnection
import json
import sys


def run(payload):
    from ccnet_probe import call
    from read_rpc_matrix import client_for, require, sha

    repo, user, tokens = payload["repo"], payload["user"], payload["tokens"]
    keys = dict(tokens)
    if payload["mysql"]:
        keys["alias"] = tokens["alternate"].upper()

    def read():
        statuses = {}
        for name, token in keys.items():
            conn = HTTPConnection("127.0.0.1", 8082, timeout=8)
            try:
                conn.request("GET", f"/repo/{repo}/commit/HEAD", headers={"Seafile-Repo-Token": token})
                response = conn.getresponse()
                response.read()
                statuses[name] = response.status
            finally:
                conn.close()
        return statuses

    if not payload["write"]:
        return {"http": read()}
    client = client_for(payload["pid"])
    result = {"warm": read(), "rpc": {}}
    for name, key, owner in (
        ("denied", "paired", "other@example.test"), ("rollback", "rollback", user),
        ("paired", "paired", user), ("retry", "paired", user),
        ("unpaired", "unpaired", user), ("alternate", "alias" if payload["mysql"] else "alternate", user),
    ):
        text, raw, decoded = call(client, ["seafile_delete_repo_token", repo, keys[key], owner])
        expected = {"error": raw["err_msg"]} if "err_msg" in raw else {"ret": raw["ret"]}
        require(decoded == expected, "单条吊销客户端解码不符")
        result["rpc"][name] = sha(text)
    require(client.calls == 6 and client.peer == payload["pid"], "吊销进程或次数不符")
    result["http"] = read()
    return result


if __name__ == "__main__":
    try:
        print(json.dumps(run(json.load(sys.stdin))))
    except Exception as exc:
        sys.exit(type(exc).__name__)
