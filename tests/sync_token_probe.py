"""仅在合成副本中调用原客户端。令牌原值不离开当前服务的探测脚本。"""

from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import sys

ISSUE = "seafile_generate_repo_token"
BY_REPO = "seafile_list_repo_tokens"
BY_USER = "seafile_list_repo_tokens_by_email"
TABLES = {
    "RepoUserToken": "repo_id,email",
    "RepoTokenPeerInfo": "peer_id,peer_ip,peer_name,sync_time,client_ver",
}


def fingerprint(value):
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{40}", value):
        raise ValueError("同步令牌类型或格式不符")
    return hashlib.sha256(value.encode()).hexdigest()


def sqlite_rows(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        conn.create_function("fingerprint", 1, fingerprint)
        return {table: [list(row) for row in conn.execute(
            f"SELECT rowid, fingerprint(token), {fields} FROM {table} ORDER BY rowid"
        )] for table, fields in TABLES.items()}


def normalized(step, aliases, text, raw, decoded):
    """只替换本次签发或本副本先前已确认的令牌。原帧中的键序、空白和其余字段保持不变。"""
    method = step["request"][0]
    result = raw["ret"]
    labels = []
    issued = None

    def replace(value):
        nonlocal text
        label = aliases.get(fingerprint(value))
        quoted = json.dumps(value)
        if label is None or text.count(quoted) != 1:
            raise ValueError("令牌引用或原始帧中的出现次数不符")
        labels.append(label)
        text = text.replace(quoted, json.dumps("$" + label))
        return "$" + label

    if "capture" in step:
        if method != ISSUE or "err_code" in raw or decoded != {"ret": result}:
            raise ValueError("签发返回或解码不符")
        issued = fingerprint(result)
        label = step["capture"]
        if issued in aliases or label in aliases.values():
            raise ValueError("重复签发或重复标识")
        aliases[issued] = label
        decoded["ret"] = replace(result)
    elif method in (BY_REPO, BY_USER) and "err_code" not in raw:
        for row, typed in zip(result or [], decoded["ret"], strict=True):
            if row["token"] != typed["token"]:
                raise ValueError("列表解码丢失令牌引用")
            typed["token"] = replace(row["token"])
    elif type(result) not in (int, type(None)):
        raise ValueError("意外的标量返回值")
    return text, labels, issued


def run(payload):
    import ccnet_probe as cc
    from read_rpc_matrix import canonical, client_for, require, sha

    cc.LISTS.add(BY_REPO)
    client = client_for(payload["pid"])
    step = payload["step"]
    request = step["request"]
    # 原版装饰器接受三参删除和含 NULL 的请求。每步只发一次，同时取得原帧及客户端解码。
    text, raw, decoded = cc.call(client, request)
    require(client.peer == payload["pid"] and client.calls == 1, "进程或调用次数不符")
    text, labels, issued = normalized(step, payload["aliases"], text, raw, decoded)
    status = raw["ret"] if type(raw["ret"]) is int else None
    error = raw.get("err_code")
    require(error is None or type(error) is int, "错误码类型不符")
    return {
        "case": {"method": request[0], "request": sha(canonical(request)), "raw": sha(text),
                 "decoded": sha(canonical(decoded)), "error": error, "status": status, "tokens": labels},
        "issued": issued,
        "rows": sqlite_rows(Path(os.environ["SEAFILE_DATA_DIR"]) / "seafile.db") if payload["sqlite"] else None,
    }


if __name__ == "__main__":
    try:
        result = run(json.load(sys.stdin))
    except Exception as exc:
        # 不回显调用参数、返回正文、数据库行或客户端异常中的业务值。
        sys.exit(type(exc).__name__)
    print(json.dumps(result))
