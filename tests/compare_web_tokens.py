#!/usr/bin/env python3
"""Replay Web access token issuance and consumption over Searpc."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import re
import socket
import stat
import subprocess
import sys
from tempfile import TemporaryDirectory
from threading import Barrier
import time

from compare_permissions import call_raw, load_scenarios, prepare, read_json, sha256
from compare_read_rpc import CompatClient, normalized_response, typed_response
from compare_share_writes import BASELINE_COMMIT, check, server, substitute


ISSUE = "seafile_web_get_access_token"
QUERY = "seafile_web_query_access_token"
TOKEN_FORMAT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def issue_token(client, request, aliases, alias):
    client.response = None
    typed = typed_response(client, ISSUE, request[1:])
    raw = client.response
    if raw is None:
        raise ValueError("签发未返回原始 JSON")
    token = raw.get("ret")
    if (
        not isinstance(token, str) or not TOKEN_FORMAT.fullmatch(token)
        or token in aliases.values() or alias in aliases
        or raw != {"ret": token} or typed != {"ret": token}
    ):
        raise ValueError(f"{alias} 的签发响应、格式或唯一性不符合契约")
    aliases[alias] = token
    # Fixture data and failure output only refer to the alias.
    return {"ret": alias}


def replay(client, steps, aliases):
    if not steps:
        raise ValueError("令牌场景未声明步骤")
    observed = []
    for step in steps:
        if seconds := step.get("wait_seconds"):
            time.sleep(seconds)
        request = [
            aliases[value[1:]] if isinstance(value, str) and value.startswith("@") else value
            for value in step["request"]
        ]
        method, *params = request
        if alias := step.get("alias"):
            raw = typed = issue_token(client, request, aliases, alias)
        else:
            client.response = None
            typed = typed_response(client, method, params)
            raw = client.response
            if raw is None:
                raise ValueError(f"{step['name']} 未返回原始 JSON")
            if method == ISSUE and raw.get("ret") is not None:
                raise ValueError(f"{step['name']} 意外签发了令牌")
            typed = json.loads(normalized_response(typed))
        observed.append({"name": step["name"], "raw": raw, "python": typed})
    return observed


def configure(root, profile):
    config = root / "seafile.conf"
    data = config.read_text(encoding="utf-8")
    if profile["enable_via_env"]:
        data = data.replace("use_go_fileserver = true", "use_go_fileserver = false")
    if "ttl" in profile:
        data += f"web_token_expire_time = {profile['ttl']}\n"
    config.write_text(data, encoding="utf-8")
    return {"ENABLE_GO_FILESERVER": "true" if profile["enable_via_env"] else "false"}


def observe(binary, root, profile):
    env = configure(root, profile)
    aliases = {}
    with server(binary, root, env_overrides=env) as (client, endpoint):
        output = replay(client, profile["steps"], aliases)
        if stat.S_IMODE(endpoint.stat().st_mode) != 0o700:
            raise ValueError("令牌 socket 权限不是 0700")
    if "after_restart" in profile:
        with server(binary, root, env_overrides=env) as (client, _):
            output += replay(client, profile["after_restart"], aliases)
    return output


def check_go_runtime(binary, root, scenario, v2, request):
    disabled = root / "disabled"
    prepare(v2, scenario, disabled)
    config = disabled / "seafile.conf"
    config.write_text(config.read_text().replace("use_go_fileserver = true\n", ""))
    with server(binary, disabled, env_overrides={"ENABLE_GO_FILESERVER": "false"}) as (client, _):
        for call in (request, [QUERY, "unknown"]):
            check("默认关闭的 RPC 响应",
                  {"err_code": 500, "err_msg": f"cannot find function {call[0]}."},
                  call_raw(client, call))

    concurrent = root / "concurrent"
    prepare(v2, scenario, concurrent)
    with server(binary, concurrent, env_overrides={"ENABLE_GO_FILESERVER": "false"}) as (client, endpoint):
        aliases = {}
        issue_token(client, request, aliases, "once")
        if sys.platform == "linux" and os.geteuid() == 0:
            check_other_user(root, endpoint)
        barrier = Barrier(8)

        def consume(_):
            reader = CompatClient(str(endpoint))
            barrier.wait(timeout=5)
            return call_raw(reader, [QUERY, aliases["once"]])

        with ThreadPoolExecutor(max_workers=8) as pool:
            replies = list(pool.map(consume, range(8)))
        repo, obj, op, user, _ = request[1:]
        expected = {"ret": {"repo-id": repo, "obj-id": obj, "op": op, "username": user}}
        if replies.count(expected) != 1 or replies.count({"ret": None}) != 7:
            raise ValueError("并发查询没有仅消费一次")
    print("Go 默认关闭、0700 socket、8 个连接并发消费检查通过")


def check_other_user(root, endpoint):
    # Allow traversal of the disposable directories so this tests the socket mode itself.
    for directory in (root, endpoint.parent.parent, endpoint.parent):
        directory.chmod(0o711)
    probe = """import errno, os, socket, sys
path = sys.argv[1]
os.stat(path)
with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
    try:
        client.connect(path)
    except PermissionError as error:
        sys.exit(0 if error.errno == errno.EACCES else 1)
    sys.exit(1)
"""
    result = subprocess.run(
        [sys.executable, "-c", probe, str(endpoint)],
        user=65534, group=65534, extra_groups=(), capture_output=True, timeout=5,
    )
    if result.returncode != 0:
        raise ValueError("其他本地账号连接时没有收到 socket 权限拒绝")
    print("Linux 其他本地账号连接 socket 时收到 EACCES")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("target_impl", choices=("c", "go"))
    parser.add_argument("target", type=Path, nargs="?")
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    try:
        socket.setdefaulttimeout(8)
        if args.target_impl == "go" and (args.target is None or args.record):
            parser.error("C 对 Go 需要 Go 二进制，冻结响应由 C 生成")
        baseline = args.baseline.resolve(strict=True)
        target = args.target.resolve(strict=True) if args.target_impl == "go" else baseline
        fixtures = args.fixtures.resolve()
        manifest = read_json(fixtures / "manifest.json")
        v2 = fixtures.parent / "v2"
        if manifest["fixture"] != "v4" or manifest["c_commit"] != BASELINE_COMMIT:
            raise ValueError("v4 基线版本不匹配")
        if sha256(v2 / "manifest.json") != manifest["v2_manifest_sha256"]:
            raise ValueError("v2 清单 SHA-256 不匹配")
        scenario, _ = load_scenarios(v2, manifest["snapshot"])
        profiles = substitute(manifest["profiles"], manifest["symbols"])
        if not profiles:
            raise ValueError("无可执行令牌场景")
        expected = {} if args.record else read_json(fixtures / "expected.json")
        result = {}
        with TemporaryDirectory(prefix="sf-token-", dir="/tmp") as directory:
            work = Path(directory)
            for name, profile in profiles.items():
                root = work / name
                root.mkdir()
                for role in ("baseline", "target"):
                    prepare(v2, scenario, root / role)
                old = observe(baseline, root / "baseline", profile)
                new = observe(target, root / "target", profile)
                if not args.record:
                    check(f"{name} 冻结响应与 C", expected[name], old)
                check(f"{name} C 与待测实例", old, new)
                print(f"{name}：{len(new)} 个令牌步骤零差异")
                result[name] = old
            if args.target_impl == "go":
                request = substitute(manifest["concurrent_issue"], manifest["symbols"])
                check_go_runtime(target, work, scenario, v2, request)
        if args.record:
            with args.record.open("x", encoding="utf-8") as output:
                json.dump(result, output, ensure_ascii=False, indent=2)
                output.write("\n")
        return 0
    except (KeyError, OSError, ValueError) as err:
        parser.exit(1, f"令牌对拍失败：{err}\n")


if __name__ == "__main__":
    raise SystemExit(main())
