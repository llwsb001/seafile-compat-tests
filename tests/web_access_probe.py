"""容器内逐步调用原版 Python 客户端。每个请求只发送一次，同时核对原文和解码结果。"""

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import sys
from threading import Barrier
import time
from uuid import UUID

from ccnet_probe import call
import read_rpc_matrix as rpc
from read_rpc_matrix import canonical, require, sha

ISSUE = "seafile_web_get_access_token"
QUERY = "seafile_web_query_access_token"
RESTART = Path("/tmp/web-restart")
CONNECTIONS = 8


def identity(pid, config, override):
    config_path = Path("/tmp/seaf/conf/seafile.conf")
    require(config_path.read_bytes() == config.encode(), "容器实际配置不符")
    prefix = b"ENABLE_GO_FILESERVER="
    environ = (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0")
    values = [v[len(prefix):].decode() for v in environ if v.startswith(prefix)]
    require(values == ([] if override is None else [override]), "运行中进程的环境开关不符")
    return hashlib.sha256(Path(rpc.CLIENT).read_bytes()).hexdigest()


def observe(client, step, tokens):
    request = step["request"]
    method = request[0]
    require(method in (ISSUE, QUERY), "非 Web 访问请求")
    args = [tokens[x[1:]] if isinstance(x, str) and x.startswith("@") else x for x in request]
    text, raw, decoded = call(client, args)
    alias = step.get("alias")
    value = raw["ret"]
    if alias:
        require(method == ISSUE and alias not in tokens and isinstance(value, str)
                and value not in tokens.values() and str(UUID(value)) == value and UUID(value).version == 4
                and raw == decoded == {"ret": value}, "签发结果、格式或唯一性不符")
        # 只替换原文中唯一的动态值，保留空格、字段次序、换行等字节差异。
        literal = json.dumps(value)
        require(text.count(literal) == 1, "签发响应原文不符")
        text = text.replace(literal, json.dumps(alias))
        raw = decoded = {"ret": alias}
        tokens[alias] = value
        result = "issued"
    elif "err_code" in raw:
        require(type(raw["err_code"]) is int and value is None, "错误响应不符")
        result = "error"
    elif value is None:
        result = "null"
    else:
        require(method == QUERY and isinstance(value, dict)
                and set(value) == {"repo-id", "obj-id", "op", "username"}, "访问对象字段不符")
        result = "access"
    return {"name": step["name"], "method": method, "request": sha(canonical(request)),
            "alias": alias, "raw": sha(text), "json": sha(canonical(raw)), "decoded": sha(canonical(decoded)),
            "result": result, "error": raw.get("err_code")}


def consume(pid, step, tokens):
    # 不复用连接。记录每条连接的实际结果，比较时只忽略线程调度决定的获胜者编号。
    barrier = Barrier(CONNECTIONS)

    def worker(_):
        client = rpc.client_for(pid)
        barrier.wait(timeout=10)
        return observe(client, step, tokens)

    with ThreadPoolExecutor(max_workers=CONNECTIONS) as pool:
        replies = list(pool.map(worker, range(CONNECTIONS)))
    outcomes = [reply["result"] for reply in replies]
    require(all(o in ("access", "null") for o in outcomes), "并发消费出现异常响应")
    ordered = sorted(replies, key=canonical)
    for i, reply in enumerate(ordered):
        reply["name"] = f"{step['name']}-{i + 1}"
    return ordered, {"connections": CONNECTIONS, "successes": outcomes.count("access"),
                     "empty": outcomes.count("null"), "outcomes": outcomes}


def run(payload):
    pid = payload["pid"]
    client = rpc.client_for(pid)
    output = {"cases": [], "issued": {},
              "client_sha256": identity(pid, payload["config"], payload["override"])}
    tokens = {}
    if payload.get("previous"):
        old = RESTART.read_text()
        require(sha(old) == payload["previous"], "重启使用的旧令牌身份不符")
        tokens["repeat"] = old
        output["previous_sha256"] = sha(old)
    start = None
    for step in payload["steps"]:
        if step.get("concurrent"):
            try:
                replies, output["concurrent"] = consume(pid, step, tokens)
            except Exception:
                raise rpc.MatrixError("consume 并发消费未完成") from None
            output["cases"].extend(replies)
            continue
        if step.get("wait_seconds"):
            wait = time.monotonic_ns()
            time.sleep(step["wait_seconds"])
            output["timing"]["wait_ns"] = time.monotonic_ns() - wait
        if step["name"] == "issue-short":
            start = time.monotonic_ns()
        case = observe(client, step, tokens)
        output["cases"].append(case)
        if alias := step.get("alias"):
            output["issued"][alias] = sha(tokens[alias])
        if step["name"] == "short-token-before-expiry":
            output["timing"] = {"before_ns": time.monotonic_ns() - start}
            require(case["result"] == "access", "到期前未读到短期令牌")
        if step["name"] == "short-token-expired":
            output["timing"]["after_ns"] = time.monotonic_ns() - start
            require(case["result"] == "null", "到期后仍能读取短期令牌")
    if payload.get("save_repeat"):
        # 调用方只在服务停写后拷出此文件，重启核对完成即随临时目录回收。
        with os.fdopen(os.open(RESTART, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as stream:
            stream.write(tokens["repeat"])
    return output


if __name__ == "__main__":
    try:
        print(json.dumps(run(json.load(sys.stdin))))
    except rpc.MatrixError as exc:
        sys.exit(str(exc))
    except Exception as exc:
        # 传输库、解码器和原版客户端的异常信息可能含业务值。
        sys.exit(type(exc).__name__)
