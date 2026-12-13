"""在同端独立副本检查分支发布、进程内事件和异步通知。"""

import argparse
from collections import Counter
import hashlib
import json
from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
PROBE = HERE / "repo_notifications_probe.py"
merge = SimpleNamespace(**runpy.run_path(str(HERE / "virtual_merge_fixture.py")))
sync = SimpleNamespace(**runpy.run_path(str(HERE / "sync_write_fixture.py")))
require = merge.require
VIRTUAL = "virtual"
TRANSFER, CONFLICT = sync.plans.TRANSFER, sync.plans.CONFLICT
URL = "http://127.0.0.1:18087/notify"


def check_pushes(observed, expected, enabled, status):
    start, end = observed["window"]
    events = observed["events"]
    require(observed["ok"] is True and type(start) is type(end) is int and start <= end
            and observed["quiet_ms"] == 300, "未完成通知采集或静默检查")
    # 同一逻辑库可能先出现直写，再出现自动合并。逐一对照实际 ID，不约束异步到达顺序。
    pairs = [(item["repo_id"], item["commit_id"]) for item in events]
    wanted = {(repo, oid): when for repo, oid, when in expected}
    require(len(wanted) == len(expected) and Counter(pairs) == Counter(wanted.keys() if enabled else ()),
            "库、提交、开关或通知次数不符")
    for event, key in zip(events, pairs, strict=True):
        repo, commit = key
        data = {"type": "repo-update", "content": {"repo_id": repo, "commit_id": commit}}
        body = json.dumps(data, separators=(",", ":")).encode()
        issued, received = event["issued"], event["received"]
        require(type(issued) is type(received) is int and start <= wanted[key] <= issued <= received <= end
                and received < issued + 300, "签发时间与发布或接收窗口不符")
        require(event == {"repo_id": repo, "commit_id": commit, "issued": issued, "received": received,
                          "type": "repo-update", "method": "POST", "path": "/notify/events",
                          "user_agent": "Seafile Server", "content_type": "application/json", "status": status,
                          "compact": True, "hs256": True, "exp_only": True, "ttl_seconds": 300,
                          "clock_checked": True, "body_sha256": hashlib.sha256(body).hexdigest()},
                "通知请求、接收结果或原始正文不符")


class Capture:
    """每个服务容器使用各自的回环接收端。控制指令不通过通知端口发送。"""

    def __init__(self, api, instance, profile, phase):
        require(profile in (VIRTUAL, TRANSFER, CONFLICT), "通知分组不符")
        self.api, self.server, self.phase = api, instance, phase
        self.enabled = profile != TRANSFER
        self.status = 503 if profile == VIRTUAL and phase == "steps" else 200
        instance.web_env.update(ENABLE_NOTIFICATION_SERVER=str(self.enabled).lower(),
                                INNER_NOTIFICATION_SERVER_URL=URL)

    def start(self):
        server = self.server
        target = "/tmp/" + PROBE.name
        self.api.docker("cp", PROBE, f"{server.container_id}:{target}")
        self.api.docker("exec", "-d", server.container_id, "uv", "run", "--offline", "--no-project",
                        "python", "-B", target, "listen")
        options = {"enabled": self.enabled, "status": self.status}
        require(server.run(PROBE, {"action": "begin", **options}) == {"ok": True, **options},
                "通知接收器没有按指定配置启动")

    def finish(self, expected):
        count = len(expected) if self.enabled else 0
        observed = self.server.run(PROBE, {"action": "end", "expect": count})
        check_pushes(observed, expected, self.enabled, self.status)
        require(self.server.run(PROBE, {"action": "finish"}) == {"ok": True}, "存在延迟或额外推送")
        return {**observed, "enabled": self.enabled, "status": self.status, "phase": self.phase,
                "container": self.server.container_id, "published": len(expected)}

    def virtual(self, writes):
        return self.finish([(w["views"][c["alias"]]["repo"], c["head"], c["ctime"])
                            for w in writes for c in w["commits"]])

    def sync(self, repo, result):
        # 同步提交由客户端预先生成，不能以提交时间作为服务端签发起点。
        return self.finish([(repo, result["writes"][c["name"]]["head"], result["http"][c["name"]]["window"][0])
                            for c in result["cases"] if c["phase"] == self.phase and c["name"] in result["writes"]])


def counts(report):
    groups = {VIRTUAL: report[VIRTUAL], **report["sync"]["profiles"]}
    totals = {}
    for profile, row in groups.items():
        phases = merge.PHASES if profile == VIRTUAL else sync.PHASES
        expected = {VIRTUAL: (4, 11, 5, 0), TRANSFER: (0, 2, 0), CONFLICT: (2, 0, 0)}[profile]
        for copy in row["instances"]:
            pushes = copy["notifications"]
            require(set(pushes) == set(phases), "缺少通知阶段")
            for phase, process, n in zip(phases, copy["processes"], expected, strict=True):
                observed = pushes[phase]
                require(observed["container"] == process["container"] and observed["phase"] == phase
                        and observed["published"] == n and len(observed["events"]) == (0 if profile == TRANSFER else n),
                        "通知没有绑定本次服务或发布次数不符")
        totals[profile] = [0 if profile == TRANSFER else n for n in expected]
    return totals


def run(api, backend, candidate=None, *, sql_dir=None):
    virtual = merge.run(api, backend, candidate, sql_dir=sql_dir, observe=Capture)
    writes = sync.run(api, backend, candidate, sql_dir=sql_dir, observe=Capture)
    programs = dict(virtual["programs"])
    require(programs.pop("config") == writes["profiles"][CONFLICT]["config"]
            and programs == writes["programs"], "两组运行的程序或默认配置不一致")
    report = {"backend": backend, VIRTUAL: virtual, "sync": writes, "programs": writes["programs"],
              "calls": virtual["calls"] + writes["calls"]}
    report["pushes"] = counts(report)
    report["sha256"] = api.digest([virtual["sha256"], writes["sha256"], report["pushes"]])
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rust-root", required=True, type=Path)
    parser.add_argument("--backend", choices=("sqlite", "mysql", "both"), default="both")
    args = parser.parse_args()
    sys.path.insert(0, str(args.rust_root.resolve() / "ci/baseline"))
    import replay
    backends = ("sqlite", "mysql") if args.backend == "both" else (args.backend,)
    print(replay.canonical({key: run(replay, key) for key in backends}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"通知自比失败，{exc}")
