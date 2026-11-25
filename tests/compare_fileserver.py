#!/usr/bin/env python3
"""Replay frozen SQLite v7 HTTP cases with real Seafile processes."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from configparser import ConfigParser
from contextlib import closing, contextmanager, nullcontext
from datetime import date, timedelta
from email.utils import parsedate_to_datetime
from hashlib import sha256 as digest
from http.client import HTTPConnection, HTTPException
from io import BytesIO
import json
from pathlib import Path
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
from compare_stage4 import capture, inspect_database, normalize, restore_archive, seed_databases
from v7_seahub import serve_check_access


HOST = "127.0.0.1"
PHASES = ("c_setup", "steps", "after_restart", "after_c_handoff")
START_TIMEOUT = 10
FIXTURE_JWT = "fixture-only-key"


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


def http_request(port: int, request: dict, symbols: dict, *, timeout: float = 8) -> dict:
    path_values = {key: quote(str(value), safe="") for key, value in symbols.items()}
    path = request["path"].format_map(path_values)
    if not path.startswith("/"):
        raise ValueError("HTTP 路径必须从 / 开始")
    if query := request.get("query"):
        path += "?" + urlencode(query, doseq=True)
    headers = dict(request.get("headers", {}))
    body = None
    if "json" in request:
        if "body" in request:
            raise ValueError("HTTP 请求同时声明 json 与 body")
        body = json.dumps(request["json"], ensure_ascii=False).encode("utf-8")
        if not any(key.lower() == "content-type" for key in headers):
            headers["Content-Type"] = "application/json"
    elif "body" in request:
        body = request["body"].encode("utf-8")
    with closing(HTTPConnection(HOST, port, timeout=timeout)) as connection:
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
            elif mode == "zip":
                data = response.read()
                if selected.get("content-length") != [str(len(data))]:
                    raise ValueError("ZIP 的 Content-Length 与实际响应大小不同")
                selected["content-length"] = ["<archive-size>"]
                observed = describe_zip(data, request.get("zip_encoding"))
            elif mode == "bytes":
                checksum = digest()
                size = 0
                while chunk := response.read(65536):
                    checksum.update(chunk)
                    size += len(chunk)
                observed = {"size": size, "sha256": checksum.hexdigest()}
            else:
                raise ValueError(f"未知 HTTP 响应记录方式 {mode}")
            return {"http": {"status": response.status, "headers": selected, "body": observed}}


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
def running_fileserver(binary: Path, root: Path, rpc_dir: Path, port: int, environment: dict):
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
            yield
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def replay(client, root: Path, port: int, steps: list, symbols: dict, aliases: dict) -> list:
    observed = []
    started = int(time.time())
    for step in steps:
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
            capture_source = result["rpc"]
        else:
            spec = substitute(step["zip_progress"], symbols)
            result = {"rpc": {"ret": zip_progress(client, spec["token"], spec.get("readiness", "once"))}}
            capture_source = result["rpc"]
        if alias := step.get("capture"):
            key = step.get("capture_key", "ret")
            if isinstance(capture_source, dict) and key not in capture_source:
                raise ValueError(f"{step['name']} 的响应缺少捕获字段 {key}")
            value = capture_source[key] if isinstance(capture_source, dict) else capture_source
            capture(value, alias, symbols, aliases, step.get("capture_pattern"))
        if queries := step.get("inspect"):
            result["sqlite"] = inspect_database(root, substitute(queries, symbols))
        fields = {name: (1, "<unix-seconds>") for name in step.get("time_fields", [])}
        observed.append(normalize({"name": step["name"], **result}, aliases, fields, started, int(time.time())))
    return observed


def observe(
    root: Path, profile: dict, c_core: Path, ports: set[int],
    *, go_core: Path | None = None, go_http: Path | None = None,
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
            "SITE_ROOT": "/",
        }
        flags = ("--enable-management-rpcs",) if use_go and profile.get("management") else ()
        writes = use_go and profile.get("share_writes", False)
        core = go_core if use_go else c_core
        routes = substitute(profile["seahub"], symbols) if phase != "c_setup" and "seahub" in profile else None
        seahub = serve_check_access(routes, FIXTURE_JWT) if routes is not None else nullcontext()
        with seahub, server(core, root, writes=writes, env_overrides=env, extra_args=flags) as (client, socket_path):
            if use_go:
                # Match the core's fixture-only JWT and keep the SQLite HTTP start isolated.
                http_env = {
                    "PATH": "/usr/local/bin:/usr/bin:/bin", "JWT_PRIVATE_KEY": FIXTURE_JWT,
                    "SEAFILE_LOG_TO_STDOUT": "true", **env,
                }
                with running_fileserver(go_http, root, socket_path.parent, port, http_env):
                    observations[phase] = replay(client, root, port, profile[phase], symbols, aliases)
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
            if overrides and (phase not in ("steps", "after_restart") or overrides.keys() - {"http", "rpc", "sqlite"}):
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
