"""Bind the reviewed performance budgets to this host's completed C baseline."""

from hashlib import sha256
import json
import math
from pathlib import Path
import sys


def main():
    baseline_path, limits_path = map(Path, sys.argv[1:])
    raw = baseline_path.read_bytes()
    baseline = json.loads(raw)
    rounds = baseline["rounds"]["C"]
    if (baseline["mode"] != "baseline" or baseline["smoke"] or baseline["failures"]
            or len(rounds) != 3 or any(row["seconds"] < 180 or row["cycles"] < 2 for row in rounds)):
        raise ValueError("C baseline must complete three full rounds")

    c = baseline["summary"]["C"]
    if c["sqlite_busy_rate"]["max"] > 0.01 or c["sqlite_lock_ms"]["p95"] > 5:
        raise ValueError("C baseline exceeds the SQLite contention budgets")
    # A 25% latency budget corresponds to retaining 80% of throughput. The RSS
    # comparison accounts for all three Go processes within a 256 MiB ceiling.
    rss_cap = min(256, 16 * math.ceil(1.5 * c["runtime_rss_mib"]["max"] / 16))
    if c["runtime_rss_mib"]["max"] > rss_cap:
        raise ValueError("C baseline exceeds the process memory budget")

    metrics = {
        "web_upload_ms": {"max_p95_ratio": 1.25},
        "web_download_ms": {"max_p95_ratio": 1.25},
        "web_upload_mib_per_s": {"min_p50_ratio": 0.80},
        "web_download_mib_per_s": {"min_p50_ratio": 0.80},
        "sync_batch_ms": {"max_p95_ratio": 1.25},
        "sync_batch_mib_per_s": {"min_p50_ratio": 0.80},
        "virtual_convergence_ms": {"max_p95_ratio": 1.25},
        "runtime_rss_mib": {"max_p95_ratio": 1.50, "max": rss_cap},
        "sqlite_lock_ms": {"max": 5},
        "sqlite_busy_rate": {"max": 0.01},
        "go_queue_depth": {"max": 4},
    }
    limits = {"c_report_sha256": sha256(raw).hexdigest(), "metrics": metrics}
    with limits_path.open("x", encoding="utf-8") as stream:
        json.dump(limits, stream, indent=2)
        stream.write("\n")
    limits_path.chmod(0o444)
    print(json.dumps({"c_summary": c, "frozen_limits": limits}, indent=2), flush=True)


if __name__ == "__main__":
    main()
