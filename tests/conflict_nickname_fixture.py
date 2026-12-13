# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""重放 v7 同名合并，从回环 Seahub 获取中文昵称并在原版接管后读回两份文件。"""

from pathlib import Path
import runpy
import subprocess
import sys
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
hub = SimpleNamespace(**runpy.run_path(str(HERE / "seahub_fixture.py")))
sync = SimpleNamespace(**runpy.run_path(str(HERE / "sync_write_fixture.py")))
probe = SimpleNamespace(**runpy.run_path(str(HERE / "conflict_nickname_probe.py")))
CONFLICT = sync.plans.CONFLICT
CHANGED = ["merged-conflict-parents", "merged-files", "c-loads-conflicting-files"]
require = sync.require


def check_copy(backend, instance, expected):
    first, restart, takeover = instance["processes"]
    require("seahub" not in restart and "seahub" not in takeover, "重启和接管不应重取昵称")
    callback = first["seahub"]
    identity = {key: value for key, value in callback.items() if key not in (*probe.EXPECTED, "calls")}
    probe.check_identity(identity, first["pid"], backend)
    require(type(callback["calls"]) is int and callback["calls"] == 1, "昵称查询次数不符")
    probe.check_callbacks([{key: callback[key] for key in probe.EXPECTED}])
    merge = instance["http"]["right-publish"]["merge"]
    stamp = merge["ctime"]
    require(merge == sync.plans.expected_merge(expected, stamp)
            and merge["commit_id"] == instance["writes"]["right-publish"]["head"],
            "昵称合并提交与预期根或分支不符")
    stopped = instance["stopped"]
    require(stopped["steps"] == stopped["after_restart"] == stopped["after_c_handoff"]
            and stopped["steps"]["head"] == merge["commit_id"], "重启或原版接管改变了合并结果")


def run(api, backend, image, candidate=None, *, sql_dir=None):
    result = sync.run(api, backend, candidate, sql_dir=sql_dir, hub=probe)
    require(result["programs"]["image"] == image and result["profiles"].keys() == {CONFLICT},
            "镜像或冲突分组不符")
    group = result["profiles"][CONFLICT]
    # 历史 v7 没有运行 Seahub。这里预期只有合并提交及两次读目录的响应会改变。
    require(result["calls"] == group["calls"] == 22 and group["historical_differences"] == CHANGED
            and sum(case["frozen"] for case in group["cases"]) == 15, "冻结请求或昵称带来的差异不符")
    symbols = sync.plans.plan(nickname=probe.NICKNAME)[CONFLICT]["symbols"]
    require(symbols["owner"] == probe.OWNER and symbols["owner"] != probe.NICKNAME
            and len(group["instances"]) == (2 if candidate is None else 3), "测试用户或副本数不符")
    for instance in group["instances"]:
        check_copy(backend, instance, symbols)
    return result


if __name__ == "__main__":
    try:
        hub.run_live_suite(None, __doc__, "conflict-nickname", run, hub.baseline)
    except subprocess.SubprocessError:
        sys.exit("Seahub 昵称回放失败，隔离实例或探针异常")
    except (OSError, RuntimeError, ValueError) as exc:
        sys.exit(f"Seahub 昵称回放失败，{exc}")
