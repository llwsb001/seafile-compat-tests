#!/usr/bin/env python3
"""Run the production Go reader against the frozen C snapshot."""

import argparse
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from verify_fixtures import extract_storage, verify_database


def main() -> int:
    parser = argparse.ArgumentParser(description="验收 Go 生产读路径")
    parser.add_argument("fixtures", type=Path)
    parser.add_argument("server", type=Path)
    args = parser.parse_args()
    fixtures = args.fixtures.resolve()
    manifest = json.loads((fixtures / "manifest.json").read_text(encoding="utf-8"))
    verify_database(fixtures / "db" / "seafile.db", manifest["seafile_db_sha256"])
    with tempfile.TemporaryDirectory(prefix="seafile-go-fixtures-") as data:
        extract_storage(fixtures, data)
        result = subprocess.run(
            ["go", "test", "./internal/seafserver", "-run", "^TestReadFixturesV1$", "-count=1", "-json", "-v"],
            cwd=args.server / "fileserver",
            env={**os.environ, "SEAFILE_FIXTURES_V1": str(fixtures), "SEAFILE_FIXTURES_DATA": data},
            stdout=subprocess.PIPE,
            text=True,
            check=False,
        )
    passed = False
    for line in result.stdout.splitlines():
        event = json.loads(line)
        if event["Action"] == "output":
            print(event["Output"], end="")
        if event["Action"] == "pass" and event.get("Test") == "TestReadFixturesV1":
            passed = True
    if result.returncode:
        return result.returncode
    if not passed:
        print("Go 验收缺少 TestReadFixturesV1 的通过结果", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
