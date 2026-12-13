"""按 v7 两个设备的输入独立构造合并树及提交。宿主和服务容器共用。"""

import json
from pathlib import Path
import runpy

commit_id = runpy.run_path(str(Path(__file__).with_name("verify_fixtures.py")))["commit_id"]


def entry(symbols, side):
    return {"id": symbols[side + "_file_id"], "mode": 0o100644, "modifier": symbols["owner"],
            "mtime": symbols[side + "_mtime"], "name": symbols[side + "_filename"], "size": symbols[side + "_size"]}


def merged_root(symbols):
    left, right = entry(symbols, "left"), entry(symbols, "right")
    if "conflict_name" in symbols:
        right["name"] = symbols["conflict_name"]
    return {"dirents": sorted([left, right], key=lambda e: e["name"], reverse=True), "type": 3, "version": 1}


def expected_merge(symbols, ctime):
    conflict = symbols.get("conflict_name")
    desc = f'Added or modified "{conflict}".\n' if conflict else "Auto merge by system"
    obj = {
        "commit_id": "", "root_id": symbols["merge_root_id"], "repo_id": symbols["repo"],
        "creator_name": symbols["owner"], "creator": "0" * 40, "description": desc, "ctime": ctime,
        "parent_id": symbols["left_commit_id"], "second_parent_id": symbols["right_commit_id"],
        "repo_name": "private", "repo_desc": "Synthetic permission fixture", "repo_category": None,
        "no_local_history": 1, "version": 1, **({"conflict": 1} if conflict else {}), "new_merge": 1,
    }
    obj["commit_id"] = commit_id(json.dumps(obj).encode())
    return obj
