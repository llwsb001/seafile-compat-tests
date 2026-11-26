#!/usr/bin/env python3
"""Replay the frozen v1 and v2 read contracts with one installed Go core."""

import argparse
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory

from compare_encryption_v1 import prepare_v1
from compare_permissions import compare, load_scenarios, prepare, read_json
from compare_share_writes import server


def v1(fixtures, baseline, candidate):
    subprocess.run([sys.executable, "tests/verify_fixtures.py", str(fixtures)], check=True)
    with TemporaryDirectory(prefix="sf-v1-", dir="/tmp") as directory:
        root = Path(directory)
        for side in ("baseline", "target"):
            prepare_v1(fixtures, root / side)
        with server(baseline, root / "baseline") as (_, old), server(candidate, root / "target") as (_, new):
            subprocess.run([sys.executable, "tests/compare_read_rpc.py", str(fixtures), str(old), str(new)], check=True)
    subprocess.run([sys.executable, "tests/compare_encryption_v1.py", str(fixtures), str(baseline), str(candidate)], check=True)


def v2(fixtures, baseline, candidate):
    for label in read_json(fixtures / "manifest.json")["scenario_sets"]:
        scenario, cases = load_scenarios(fixtures, label)
        with TemporaryDirectory(prefix="sf-v2-", dir="/tmp") as directory:
            root = Path(directory)
            for side in ("baseline", "target"):
                prepare(fixtures, scenario, root / side)
            with server(baseline, root / "baseline") as (_, old), server(candidate, root / "target") as (_, new):
                if compare(label, scenario, cases, old, new):
                    raise ValueError(f"v2 {label} 发现差异")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("baseline", type=Path)
    parser.add_argument("candidate", type=Path)
    parser.add_argument("--v1", type=Path)
    args = parser.parse_args()
    baseline, candidate = (binary.resolve(strict=True) for binary in (args.baseline, args.candidate))
    if args.v1:
        v1(args.v1.resolve(strict=True), baseline, candidate)
    else:
        print("v1 冻结归档由持有者提供，此运行执行 v2", flush=True)
    v2(Path("fixtures/v2").absolute(), baseline, candidate)


if __name__ == "__main__":
    main()
