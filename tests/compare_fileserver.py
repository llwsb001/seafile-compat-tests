#!/usr/bin/env python3
"""Replay frozen SQLite v7 HTTP cases with real Seafile processes."""

import argparse
from base64 import b64decode, urlsafe_b64decode
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from contextlib import closing, contextmanager, nullcontext
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256 as digest
import hmac
from http.client import HTTPConnection, HTTPException
from io import BytesIO
import json
from pathlib import Path
import re
import socket
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, BrokenBarrierError
import time
from urllib.parse import quote, urlencode
from zipfile import BadZipFile, ZipFile

from compare_permissions import call_raw, load_scenarios, prepare, read_json, sha256
from compare_share_writes import BASELINE_COMMIT, check, server, substitute
from compare_stage4 import capture, capture_queries, inspect_database, normalize, restore_archive, seed_databases
from verify_fixtures import load_json
from v7_seahub import serve_check_access


HOST = "127.0.0.1"
PHASES = ("c_setup", "steps", "after_restart", "after_c_handoff")
START_TIMEOUT = 10
FIXTURE_JWT = "fixture-only-key"
FIXTURE_JWT_KEY = FIXTURE_JWT.encode("ascii")


def reserve_port(used: set[int]) -> int:
    while True:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as candidate:
            candidate.bind((HOST, 0))
            port = candidate.getsockname()[1]
            if port not in used:
                used.add(port)
                return port


def configure(root: Path, port: int, *, go: bool, overrides: dict) -> None:
    conf = root / "seafile.conf"
    config = ConfigParser(interpolation=None)
    with conf.open(encoding="utf-8") as source:
        config.read_file(source)
    for section, values in overrides.items():
        if not config.has_section(section):
            config.add_section(section)
        for name, value in values.items():
            config[section][name] = str(value).lower() if isinstance(value, bool) else str(value)
    config["fileserver"].update({
        "host": HOST, "port": str(port), "use_go_fileserver": str(go).lower(),
    })
    with conf.open("w", encoding="utf-8") as output:
        config.write(output)


def read_object_frames(response) -> list[dict]:
    frames = []
    while header := response.read(44):
        if len(header) != 44 or not re.fullmatch(rb"[a-f0-9]{40}", header[:40]):
            raise ValueError("FS 对象帧头不完整或 ID 格式错误")
        size = int.from_bytes(header[40:], "big")
        payload = response.read(size)
        if len(payload) != size:
            raise ValueError("FS 对象帧长度与有效载荷不符")
        frames.append({"id": header[:40].decode("ascii"), "size": size, "sha256": digest(payload).hexdigest()})
    return frames


def notification_claims(response, started: int) -> dict:
    def decode(value):
        return urlsafe_b64decode(value + "=" * (-len(value) % 4))

    header, payload, signature = json.loads(response.read())["jwt_token"].split(".")
    check("通知 JWT 签名算法", "HS256", json.loads(decode(header))["alg"])
    expected_signature = hmac.digest(FIXTURE_JWT_KEY, f"{header}.{payload}".encode("ascii"), "sha256")
    if not hmac.compare_digest(decode(signature), expected_signature):
        raise ValueError("通知 JWT 签名不匹配")
    claims = json.loads(decode(payload))
    lifetime = 72 * 3600
    if not started + lifetime <= claims["exp"] <= int(time.time()) + lifetime:
        raise ValueError("通知 JWT 有效期不匹配")
    return claims | {"exp": "<72h>"}


def multipart_body(parts: list) -> tuple[str, bytes]:
    boundary = "sqlite-v7-fixture-form-boundary"
    delimiter = ("--" + boundary).encode("ascii")
    buffers = []
    for part in parts:
        name = part["name"]
        if not name or not name.isascii() or not name.replace("_", "").isalnum():
            raise ValueError("multipart 字段名无效")
        disposition = f'Content-Disposition: form-data; name="{name}"'
        if "filename" in part:
            filename = part["filename"]
            if any(character in filename for character in ('\r', '\n', '"', "\\")):
                raise ValueError("multipart 样本文件名含保留字符")
            disposition += f'; filename="{filename}"\r\nContent-Type: application/octet-stream'
        body = part["text"].encode("utf-8")
        if delimiter in body:
            raise ValueError("multipart 样本正文含分隔符")
        buffers.extend((delimiter, b"\r\n", disposition.encode("utf-8"), b"\r\n\r\n", body, b"\r\n"))
    buffers.extend((delimiter, b"--\r\n"))
    return f"multipart/form-data; boundary={boundary}", b"".join(buffers)


def probe_upload_progress(port: int, progress_id: str, length: int, timeout: float) -> str:
    path = "/upload_progress?" + urlencode({"X-Progress-ID": progress_id, "callback": "v7Progress"})
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with closing(HTTPConnection(HOST, port, timeout=timeout)) as probe:
            probe.request("GET", path)
            with probe.getresponse() as response:
                data = response.read().decode("utf-8")
                if response.status == 200:
                    if not data.startswith("v7Progress(") or not data.endswith(");"):
                        raise ValueError("上传进度不是预期的 JSONP 响应")
                    progress = json.loads(data[len("v7Progress("):-2])
                    if 0 < progress["uploaded"] < progress["length"] == length:
                        return "partial"
        time.sleep(0.05)
    raise ValueError("服务端没有返回未完成的上传进度")


def http_request(port: int, request: dict, symbols: dict, *, timeout: float = 8) -> dict:
    path_values = {key: quote(str(value), safe="") for key, value in symbols.items()}
    path = request["path"].format_map(path_values)
    if not path.startswith("/"):
        raise ValueError("HTTP 路径必须从 / 开始")
    query = request.get("query", {})
    if query:
        path += "?" + urlencode(query, doseq=True)
    headers = dict(request.get("headers", {}))
    body = None
    if len({"json", "body", "body_base64", "multipart"}.intersection(request)) > 1:
        raise ValueError("HTTP 请求声明了多种正文格式")
    if "json" in request:
        body = json.dumps(request["json"], ensure_ascii=False).encode("utf-8")
        if not any(key.lower() == "content-type" for key in headers):
            headers["Content-Type"] = "application/json"
    elif "body" in request:
        body = request["body"].encode("utf-8")
    elif "body_base64" in request:
        body = b64decode(request["body_base64"], validate=True)
    elif "multipart" in request:
        content_type, body = multipart_body(request["multipart"])
        if any(key.lower() == "content-type" for key in headers):
            raise ValueError("multipart 由回放器设置 Content-Type")
        headers["Content-Type"] = content_type
    started = int(time.time())
    with closing(HTTPConnection(HOST, port, timeout=timeout)) as connection:
        if request.get("interrupt_multipart"):
            if "multipart" not in request:
                raise ValueError("中断场景需要 multipart 正文")
            headers["Content-Length"] = str(len(body))
            partial_body = body.rsplit(b"\r\n", 2)[0][:-1]
            connection.request(request["method"], path, body=partial_body, headers=headers)
            connection.sock.shutdown(socket.SHUT_WR)
            try:
                with connection.getresponse() as response:
                    response.read()
            except (ConnectionResetError, HTTPException):
                pass
            return {"http": {"body": {"client": "interrupted"}}}
        progress = None
        if request.get("probe_upload_progress"):
            if "multipart" not in request or not (progress_id := query.get("X-Progress-ID")):
                raise ValueError("上传进度场景需要 multipart 正文及 X-Progress-ID")
            headers["Content-Length"] = str(len(body))
            split = len(body) // 2
            connection.request(request["method"], path, body=body[:split], headers=headers)
            progress = probe_upload_progress(port, progress_id, len(body), timeout)
            connection.send(body[split:])
        else:
            connection.request(request["method"], path, body=body, headers=headers)
        with connection.getresponse() as response:
            selected = {
                name.lower(): [value for key, value in response.getheaders() if key.lower() == name.lower()]
                for name in request.get("response_headers", [])
            }
            for name in request.get("response_http_dates", []):
                values = selected[name.lower()]
                for value in values:
                    dt = parsedate_to_datetime(value)
                    if dt.utcoffset() != timedelta(0) or abs(time.time() - dt.timestamp()) > timeout + 1:
                        raise ValueError(f"{name} 不在回放时间范围内")
                selected[name.lower()] = ["<http-date>"] * len(values)
            if request.get("response_date_filename"):
                today = date.today().isoformat()
                names = selected["content-disposition"]
                if len(names) != 1 or f"documents-export-{today}.zip" not in names[0]:
                    raise ValueError("多文件 ZIP 下载名称的日期与回放日期不符")
                selected["content-disposition"] = [names[0].replace(today, "<date>")]
            mode = request.get("response", "bytes")
            if mode == "json":
                observed = json.loads(response.read())
                if sort_key := request.get("sort_json_by"):
                    observed.sort(key=lambda row: row[sort_key])
            elif mode == "zip":
                data = response.read()
                if selected.get("content-length") != [str(len(data))]:
                    raise ValueError("ZIP 的 Content-Length 与实际响应大小不同")
                selected["content-length"] = ["<archive-size>"]
                observed = describe_zip(data, request.get("zip_encoding"))
            elif mode == "status":
                observed = None
            elif mode == "pack-fs":
                observed = read_object_frames(response)
            elif mode == "notification-jwt":
                observed = notification_claims(response, started)
            elif mode == "bytes":
                checksum = digest()
                size = 0
                while chunk := response.read(65536):
                    checksum.update(chunk)
                    size += len(chunk)
                observed = {"size": size, "sha256": checksum.hexdigest()}
            else:
                raise ValueError(f"未知 HTTP 响应记录方式 {mode}")
            result = {"status": response.status, "headers": selected, "body": observed}
            if progress:
                result["progress"] = progress
            return {"http": result}


def describe_zip(data, legacy_encoding):
    entries = []
    with ZipFile(BytesIO(data)) as archive:
        for entry in archive.infolist():
            name = entry.filename
            if legacy_encoding and not entry.flag_bits & 0x800:
                name = name.encode("cp437").decode(legacy_encoding)
            if entry.is_dir():
                entries.append({"directory": name})
            else:
                with archive.open(entry) as content:
                    entries.append({"file": name, "size": entry.file_size, "sha256": digest(content.read()).hexdigest()})
    return sorted(entries, key=lambda entry: entry.get("file", entry.get("directory")))


def zip_progress(client, token, readiness):
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline:
        raw = client.query_zip_progress(token)
        progress = json.loads(raw) if raw is not None else None
        if readiness == "once" or progress is None or progress["failed"] or progress["canceled"]:
            return progress
        if progress["zipped"] == progress["total"]:
            return progress
        time.sleep(0.03)
    raise ValueError("ZIP 准备超时")


def await_http(port: int, process=None) -> None:
    deadline = time.monotonic() + START_TIMEOUT
    while time.monotonic() < deadline and (process is None or process.poll() is None):
        try:
            result = http_request(port, {
                "method": "GET", "path": "/protocol-version", "response": "json",
            }, {}, timeout=0.3)
        except (OSError, HTTPException):
            time.sleep(0.05)
            continue
        check("HTTP 就绪响应", {"status": 200, "headers": {}, "body": {"version": 2}}, result["http"])
        return
    raise ValueError("HTTP 未在启动时限内就绪")


@contextmanager
def running_fileserver(binary: Path, root: Path, rpc_dir: Path, port: int, environment: dict,
                       *, require_running: bool = False):
    log = rpc_dir / "fileserver.log"
    args = [
        str(binary), "-F", str(root), "-d", str(root / "data"), "-c", str(root / "ccnet"),
        "-p", str(rpc_dir), "-l", "-",
    ]
    with log.open("w") as output, subprocess.Popen(
        args, env=environment, stdout=output, stderr=subprocess.STDOUT,
    ) as process:
        try:
            try:
                await_http(port, process)
            except (ValueError, OSError) as error:
                raise ValueError(f"Go fileserver 启动失败：{error}\n{log.read_text()[-4000:]}") from error
            yield process
            if require_running and process.poll() is not None:
                raise ValueError(f"{binary} 意外退出（{process.returncode}）\n{log.read_text()[-4000:]}")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def virtual_projections(root: Path, repos: dict) -> dict:
    queries = {
        label: {
            "sql": """SELECT v.origin_repo, v.path, v.base_commit, origin.commit_id, view.commit_id
                      FROM VirtualRepo v
                      JOIN Branch origin ON origin.repo_id = v.origin_repo AND origin.name = 'master'
                      JOIN Branch view ON view.repo_id = v.repo_id AND view.name = 'master'
                      WHERE v.repo_id = ?""",
            "params": [repo],
        }
        for label, repo in repos.items()
    }
    storage = root / "data/storage"
    observations = {}
    for label, rows in inspect_database(root, queries).items():
        ((origin, path, base, origin_head, virtual_head),) = rows
        root_id = load_json(storage, "commits", repos[label], virtual_head)["root_id"]

        def project(commit_id):
            directory = load_json(storage, "commits", origin, commit_id)["root_id"]
            for name in path.strip("/").split("/"):
                entries = load_json(storage, "fs", origin, directory)["dirents"]
                (directory,) = (entry["id"] for entry in entries
                                if entry["name"] == name and entry["mode"] & 0o040000)
            return directory

        observations[label] = {"path": path, "matches_base": root_id == project(base),
                               "matches_origin": root_id == project(origin_head)}
    return observations


def replay(client, root: Path, port: int, steps: list, symbols: dict, aliases: dict, *, go=False) -> list:
    observed = []
    started = int(time.time())
    for step in steps:
        if step.get("go_only") and not go:
            observed.append({"name": step["name"]})
            continue
        if seconds := step.get("wait_seconds"):
            time.sleep(seconds)
        if sum(key in step for key in ("http", "rpc", "zip_progress")) != 1:
            raise ValueError(f"{step['name']} 需要声明一个 http、rpc 或 zip_progress 请求")
        if "http" in step:
            request = substitute(step["http"], symbols)
            concurrency = step.get("concurrency", 1)
            if type(concurrency) is not int or concurrency < 1:
                raise ValueError(f"{step['name']} 的并发数必须是正整数")
            if concurrency == 1:
                result = http_request(port, request, symbols)
                if "await_status" in step:
                    deadline = time.monotonic() + 3
                    while (result["http"]["status"] != step["await_status"]
                           and time.monotonic() < deadline):
                        time.sleep(0.05)
                        result = http_request(port, request, symbols)
                capture_source = result["http"]["body"]
            else:
                if "capture" in step:
                    raise ValueError(f"{step['name']} 的并发请求无法捕获单个响应")
                ready = Barrier(concurrency)

                def send(_):
                    try:
                        ready.wait(timeout=5)
                    except BrokenBarrierError as error:
                        raise ValueError(f"{step['name']} 的并发请求未同时就绪") from error
                    return http_request(port, request, symbols)["http"]

                with ThreadPoolExecutor(max_workers=concurrency) as pool:
                    responses = pool.map(send, range(concurrency))
                    result = {"http": sorted(responses, key=lambda response: json.dumps(response, sort_keys=True))}
                capture_source = None
        elif "rpc" in step:
            request = substitute(step["rpc"], symbols)
            args = [json.dumps(item["json"], ensure_ascii=False) if isinstance(item, dict) else item for item in request]
            result = {"rpc": call_raw(client, args)}
            if "await_ret" in step:
                expected = {"ret": substitute(step["await_ret"], symbols)}
                deadline = time.monotonic() + 3
                while result["rpc"] != expected and time.monotonic() < deadline:
                    time.sleep(0.05)
                    result = {"rpc": call_raw(client, args)}
                check(step["name"], expected, result["rpc"])
            capture_source = result["rpc"]
        else:
            spec = substitute(step["zip_progress"], symbols)
            result = {"rpc": {"ret": zip_progress(client, spec["token"], spec.get("readiness", "once"))}}
            capture_source = result["rpc"]
        if alias := step.get("capture"):
            value = capture_source
            if isinstance(value, dict):
                if "err_code" in value:
                    raise ValueError(f"{step['name']}：RPC {value['err_code']}：{value.get('err_msg')}")
                key = step.get("capture_key", "ret")
                for component in (key if isinstance(key, list) else [key]):
                    if not isinstance(value, dict) or component not in value:
                        raise ValueError(f"{step['name']} 的响应缺少捕获字段 {component}")
                    value = value[component]
            capture(value, alias, symbols, aliases, step.get("capture_pattern"))
        if queries := (step.get("go_inspect") if go else None) or step.get("inspect"):
            queries = substitute(queries, symbols)
            result["sqlite"] = inspect_database(root, queries)
            if "await_sqlite" in step:
                expected = substitute(step["await_sqlite"], symbols)
                deadline = time.monotonic() + 5
                while result["sqlite"] != expected and time.monotonic() < deadline:
                    time.sleep(0.05)
                    result["sqlite"] = inspect_database(root, queries)
                check(step["name"], expected, result["sqlite"])
            capture_queries(result["sqlite"], queries, symbols, aliases)
        if repos := step.get("virtual_projections"):
            repos = substitute(repos, symbols)
            deadline = time.monotonic() + 5
            while True:
                projections = virtual_projections(root, repos)
                if all(view["matches_base"] and view["matches_origin"] for view in projections.values()):
                    break
                if time.monotonic() >= deadline:
                    raise ValueError(f"{step['name']} 的视图未与原库和 base commit 汇合：{projections}")
                time.sleep(0.05)
            result["virtual"] = projections
        fields = {name: (1, "<unix-seconds>") for name in step.get("time_fields", [])}
        observed.append(normalize({"name": step["name"], **result}, aliases, fields, started, int(time.time())))
    return observed


def observe(
    root: Path, profile: dict, c_core: Path, ports: set[int],
    *, go_core: Path | None = None, go_http: Path | None = None, require_running: bool = False,
) -> dict:
    symbols = profile.get("symbols", {}).copy()
    aliases = {}
    for name, source in profile.get("inputs", {}).items():
        # Each fixture file is generated once on its own data copy.
        path = root / f"input-{name}"
        with path.open("xb") as output:
            for part in source:
                output.write(part["text"].encode("utf-8") * part.get("repeat", 1))
        symbols[name] = str(path)
    seed_databases(root, substitute(profile.get("seed", []), symbols))
    observations = {}
    for phase in PHASES:
        if phase not in profile:
            continue
        use_go = go_core is not None and phase in ("steps", "after_restart")
        port = reserve_port(ports)
        configure(root, port, go=use_go, overrides=profile.get("config", {}))
        env = {
            "ENABLE_GO_FILESERVER": str(use_go).lower(),
            "ENABLE_NOTIFICATION_SERVER": "false",
            "TZ": "UTC",
            "SITE_ROOT": "/",
        }
        if profile.get("notification"):
            env.update({
                "ENABLE_NOTIFICATION_SERVER": "true",
                "INNER_NOTIFICATION_SERVER_URL": "http://127.0.0.1:1",
            })
        flags = ("--enable-management-rpcs",) if use_go and profile.get("management") else ()
        writes = use_go and profile.get("share_writes", False)
        core = go_core if use_go else c_core
        routes = substitute(profile["seahub"], symbols) if phase != "c_setup" and "seahub" in profile else None
        seahub = serve_check_access(routes, FIXTURE_JWT) if routes is not None else nullcontext()
        with seahub, server(core, root, writes=writes, env_overrides=env, extra_args=flags,
                            require_running=require_running) as (client, socket_path):
            if use_go:
                # Match the core's fixture-only JWT and keep the SQLite HTTP start isolated.
                http_env = {
                    "PATH": "/usr/local/bin:/usr/bin:/bin", "JWT_PRIVATE_KEY": FIXTURE_JWT,
                    "SEAFILE_LOG_TO_STDOUT": "true", **env,
                }
                with running_fileserver(go_http, root, socket_path.parent, port, http_env, require_running=require_running):
                    observations[phase] = replay(client, root, port, profile[phase], symbols, aliases, go=True)
            else:
                try:
                    await_http(port)
                except ValueError as error:
                    log = (socket_path.parent / "server.log").read_text()
                    raise ValueError(f"C HTTP 启动失败：{error}\n{log[-4000:]}") from error
                observations[phase] = replay(client, root, port, profile[phase], symbols, aliases)
    return observations


def expected_for_go(baseline: dict, profile: dict) -> dict:
    expected = {}
    for phase, observations in baseline.items():
        steps = []
        for step, result in zip(profile[phase], observations, strict=True):
            overrides = step.get("go_expected", {})
            if overrides and (phase not in ("steps", "after_restart") or overrides.keys() - {"http", "rpc", "sqlite", "virtual"}):
                raise ValueError(f"{step['name']} 的 Go 预期无效")
            steps.append(result | overrides)
        expected[phase] = steps
    return expected


def validate_profile(profile: dict) -> None:
    if not profile.get("steps"):
        raise ValueError("场景没有步骤")
    for phase in PHASES:
        if phase in profile:
            names = [step["name"] for step in profile[phase]]
            if not names or len(set(names)) != len(names):
                raise ValueError(f"{phase} 为空或存在重名步骤")
            for step in profile[phase]:
                if step.get("go_only") and (phase not in ("steps", "after_restart") or not step.get("go_expected")):
                    raise ValueError(f"{step['name']} 的 Go 专用步骤需要 Go 运行阶段和预期结果")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("suite")
    parser.add_argument("baseline", type=Path)
    parser.add_argument("impl", choices=("c", "go"))
    parser.add_argument("--go-core", type=Path)
    parser.add_argument("--go-fileserver", type=Path)
    parser.add_argument("--record", type=Path)
    args = parser.parse_args()
    try:
        if args.record and (args.impl != "c" or args.suite == "all"):
            parser.error("记录冻结响应时需要单个 C 场景组")
        if args.impl == "go" and (not args.go_core or not args.go_fileserver):
            parser.error("C 对 Go 需要 Go 核心和 Go fileserver 二进制")
        if args.impl == "c" and (args.go_core or args.go_fileserver):
            parser.error("C 对 C 使用同一锁定的 C 二进制")
        baseline = args.baseline.resolve(strict=True)
        go_core = args.go_core.resolve(strict=True) if args.go_core else None
        go_http = args.go_fileserver.resolve(strict=True) if args.go_fileserver else None
        fixtures = args.fixtures.resolve()
        v2 = fixtures.parent / "v2"
        manifest = read_json(fixtures / "manifest.json")
        if manifest["fixture"] != "v7" or manifest["c_commit"] != BASELINE_COMMIT:
            raise ValueError("v7 基线版本不匹配")
        if sha256(v2 / "manifest.json") != manifest["v2_manifest_sha256"]:
            raise ValueError("v2 清单 SHA-256 不匹配")
        if args.suite == "all":
            paths = [path for path in sorted(fixtures.glob("*.json"))
                     if path.name != "manifest.json" and not path.name.endswith(".expected.json")]
        else:
            paths = [fixtures / f"{args.suite}.json"]
        if not paths:
            raise ValueError("没有可运行的场景组")
        socket.setdefaulttimeout(8)
        for path in paths:
            profiles = read_json(path)["profiles"]
            if not profiles:
                raise ValueError(f"{path.stem} 没有可运行的场景")
            frozen = {} if args.record else read_json(path.with_suffix(".expected.json"))
            if not args.record:
                check(f"{path.stem} 冻结场景", sorted(profiles), sorted(frozen))
            recorded = {}
            for name, profile in profiles.items():
                validate_profile(profile)
                snapshot, _ = load_scenarios(v2, profile["snapshot"])
                ports: set[int] = set()
                with TemporaryDirectory(prefix="sf-v7-", dir="/tmp") as directory:
                    root = Path(directory)
                    for role in ("c", "target"):
                        prepare(v2, snapshot, root / role)
                        if archive := profile.get("archive"):
                            restore_archive(fixtures.parent, root / role, archive)
                    old = observe(root / "c", profile, baseline, ports)
                    if not args.record:
                        check(f"{path.stem}/{name} 冻结响应与 C", frozen[name], old)
                    new = observe(root / "target", profile, baseline, ports, go_core=go_core, go_http=go_http)
                    expected = expected_for_go(old, profile) if go_core else old
                    check(f"{path.stem}/{name} C 与待测实例", expected, new)
                recorded[name] = old
                count = sum(map(len, new.values()))
                print(f"{path.stem}/{name}：C/{args.impl.upper()} 通过 {count} 步")
            if args.record:
                with args.record.open("x", encoding="utf-8") as output:
                    json.dump(recorded, output, ensure_ascii=False, indent=2)
                    output.write("\n")
        return 0
    except (KeyError, ValueError, OSError, sqlite3.Error, HTTPException, BadZipFile) as error:
        parser.exit(1, f"v7 对拍失败：{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
