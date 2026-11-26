#!/usr/bin/env python3
"""Replay frozen v8 lifecycle profiles through real Python RPC or HTTP."""

import argparse
from http.client import HTTPException
from pathlib import Path
import socket
import sqlite3
import tarfile
from tempfile import TemporaryDirectory
from zipfile import BadZipFile

import compare_fileserver as http
from compare_permissions import read_json
from compare_share_writes import check
import compare_stage4 as rpc
from sqlite_v8 import load_fixtures, prepare_copy, record_expected, suite_paths


def compare_suite(path, fixtures, v2, args):
    suite = read_json(path)
    runner = suite.get("runner", "rpc")
    if runner not in ("rpc", "http"):
        raise ValueError(f"{path.stem} 的 runner 无效：{runner}")
    profiles = suite["profiles"]
    if not profiles:
        raise ValueError(f"{path.stem} 没有可运行的场景")
    frozen = {} if args.record else read_json(path.with_suffix(".expected.json"))
    if not args.record:
        check(f"{path.stem} 冻结场景", sorted(profiles), sorted(frozen))

    recorded = {}
    for name, profile in profiles.items():
        label = f"{path.stem}/{name}"
        http.validate_profile(profile)
        use_go = args.impl == "go" and not profile.get("c_only", False)
        if use_go and runner == "http" and not args.go_fileserver:
            raise ValueError(f"{label} 需要 Go fileserver 二进制")
        with TemporaryDirectory(prefix="sf-v8-", dir="/tmp") as directory:
            roots = [Path(directory).resolve() / role for role in ("baseline", "target")]
            for root in roots:
                prepare_copy(fixtures, v2, root, profile)
            if runner == "http":
                ports = set()
                try:
                    old = http.observe(roots[0], profile, args.baseline, ports, require_running=True)
                except ValueError as error:
                    raise ValueError(f"{label} C 基线：{error}") from error
                try:
                    new = http.observe(roots[1], profile, args.baseline, ports, require_running=True,
                                       go_core=args.go_core if use_go else None,
                                       go_http=args.go_fileserver if use_go else None)
                except ValueError as error:
                    target = "Go" if use_go else "C"
                    raise ValueError(f"{label} 待测 {target}：{error}") from error
                expected = http.expected_for_go(old, profile) if use_go else old
            else:
                old = rpc.observe(args.baseline, args.baseline, roots[0], profile, go=False, require_running=True)
                new = rpc.observe(args.go_core if use_go else args.baseline, args.baseline,
                                  roots[1], profile, go=use_go, require_running=True)
                expected = rpc.expected_for_go(old, profile)[0] if use_go else old

        if not args.record:
            check(f"{label} 冻结响应与 C", frozen[name], old)
        check(f"{label} C 与待测实例", expected, new)
        recorded[name] = old
        count = sum(len(step) > 1 for steps in new.values() for step in steps)
        print(f"{label}：C/{'Go' if use_go else 'C'} 通过 {count} 步")
    if args.record:
        record_expected(args.record, recorded)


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
    if args.record and (args.impl != "c" or args.suite == "all"):
        parser.error("记录冻结响应时需要单个 C 场景组")
    if args.impl == "go" and not args.go_core:
        parser.error("C 对 Go 需要 Go 核心二进制")
    if args.impl == "c" and (args.go_core or args.go_fileserver):
        parser.error("C 对 C 使用同一锁定的 C 二进制")
    try:
        socket.setdefaulttimeout(8)
        args.baseline = args.baseline.resolve(strict=True)
        if args.go_core:
            args.go_core = args.go_core.resolve(strict=True)
        if args.go_fileserver:
            args.go_fileserver = args.go_fileserver.resolve(strict=True)
        fixtures = args.fixtures.resolve()
        v2 = load_fixtures(fixtures)
        for path in suite_paths(fixtures, args.suite):
            compare_suite(path, fixtures, v2, args)
        return 0
    except (KeyError, OSError, ValueError, sqlite3.Error, HTTPException, BadZipFile, tarfile.TarError) as error:
        parser.exit(1, f"v8 生命周期对拍失败：{error}\n")


if __name__ == "__main__":
    raise SystemExit(main())
