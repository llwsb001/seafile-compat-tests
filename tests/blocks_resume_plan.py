"""锁定 v7 的 39 个回放步骤，另测进度冲突、其它表单路由及原版续传接管。"""

from datetime import datetime
import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace

form = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("multipart_plan.py"))))
base, cc, require, PHASES, MANIFEST = form.base, form.cc, form.require, form.PHASES, form.MANIFEST
ISSUE, SYNC, OFFSET = form.ISSUE, form.SYNC, "seafile_get_upload_tmp_file_offset"
PROFILE = "blocks-and-resume"
BLOCKS = "caa6654866cb056e61bd0192d407fb253f666f7f2524773fdf954e10aa71ef71"
HISTORY = "b598efb164a26ec51eddade93810bbf6f668e83c381503a5d67e98e10237608c"
FILE_MTIME = "2023-09-27T10:18:26Z"
STAMP = int(datetime.fromisoformat(FILE_MTIME).timestamp())


def offset(name, filename, stamp=STAMP):
    return {"name": name, "rpc": [OFFSET, "$repo", "/" + filename, stamp]}


def chunk(name, route, token, filename, text, *, last=False):
    update = route.startswith("update-")
    target = form.field("target_file", "/" + filename) if update else form.field("parent_dir", "/")
    parts = [target, form.field("last_modify" if last else "file_mtime", FILE_MTIME), form.file(filename, text)]
    headers = {"Content-Range": "bytes 4-7/8" if last else "bytes 0-3/8",
               "Content-Disposition": f'attachment; filename="{filename}"'}
    return form.post(name, route, parts, token=token, headers=headers,
                     response="bytes" if update and (last or route == "update-aj") else "json",
                     **({"query": {"ret-json": 1}} if route == "upload-api" else {}))


def supplement(profile):
    # 两个真实块交错引用 800 次。单行 blockids 达 70400 字节，检验分批解析及重复 ID 的顺序。
    pair = ["second block\n", "first block\n"]
    ordered = [hashlib.sha1(text.encode()).hexdigest() for text in pair] * 800
    large = form.post("long-block-list", "upload-blks-api", [
        form.field("parent_dir", "/"), form.field("file_name", "repeat.txt"),
        form.field("file_size", "20000"), form.field("blockids", json.dumps(ordered)),
    ], token="blocks", query={"commitonly": 1, "ret-json": 1}, response="json")
    pos = next(i for i, step in enumerate(profile["steps"]) if step["name"] == "issue-resume-token")
    profile["steps"].insert(pos, large)
    progress = {"X-Progress-ID": "v7-interrupted"}
    profile["steps"] += [
        form.post("progress-interrupted", "upload-api", [form.field("parent_dir", "/"),
                  form.file("partial.txt", "0123456789abcdef" * 128)], token="resume", query=progress,
                  probe_upload_progress=True, interrupt_multipart=True),
        {"name": "interrupted-progress-cleared", "await_status": 400,
         "http": {"method": "GET", "path": "/upload_progress", "query": {**progress, "callback": "v7Progress"}}},
    ]
    for route in ("upload-raw-blks-api", "upload-blks-api", "update-blks-api"):
        profile["steps"].append({"name": "options-" + route,
                                 "http": {"method": "OPTIONS", "path": "/" + route + "/absent"}})
    profile["after_restart"] += [
        chunk("ajax-first", "upload-aj", "resume_new", "ajax.txt", "ajax"),
        offset("ajax-offset", "ajax.txt"),
        chunk("ajax-finish", "upload-aj", "resume_new", "ajax.txt", "done", last=True),
        {"name": "issue-update-token", "rpc": [ISSUE, "$repo", "dummy", "update", "$owner", 0],
         "capture": "update_file"},
        chunk("update-first", "update-api", "update_file", "ajax.txt", "edit"),
        offset("update-offset", "ajax.txt"),
        chunk("update-finish", "update-api", "update_file", "ajax.txt", "done", last=True),
        chunk("ajax-update-rejects-range", "update-aj", "update_file", "ajax.txt", "solo"),
        offset("ajax-update-no-offset", "ajax.txt", 0),
        chunk("handoff-first", "upload-api", "resume_new", "handoff.txt", "left"),
        offset("handoff-offset", "handoff.txt"),
    ]
    profile["after_c_handoff"] += [
        {"name": "c-reads-long-block-list", "rpc": ["seafile_get_file_id_by_path", "$repo", "/repeat.txt"]},
        offset("c-handoff-offset", "handoff.txt"),
        {"name": "issue-handoff-token",
         "rpc": [ISSUE, "$repo", '{"parent_dir":"/"}', "upload", "$owner", 0], "capture": "handoff"},
        chunk("c-handoff-finish", "upload-api", "handoff", "handoff.txt", "rght", last=True),
        {**offset("c-handoff-cleared", "handoff.txt", 0), "await_ret": 0},
        {"name": "read-handoff-file", "rpc": ["seafile_get_file_id_by_path", "$repo", "/handoff.txt"],
         "capture": "handoff_file"},
        {"name": "issue-handoff-download",
         "rpc": [ISSUE, "$repo", "$handoff_file", "download", "$owner", 0], "capture": "handoff_download"},
        {"name": "download-handoff-file", "http": {"method": "GET", "path": "/files/{handoff_download}/handoff.txt"}},
    ]


def publications(profile):
    """从原始上传和有序块列表推导文件字节。部分上传及未提交块不发布。"""
    blocks, starts = {}, {}
    for phase in PHASES:
        for step in profile[phase]:
            spec = step.get("http", {})
            if spec.get("method") != "POST":
                continue
            step["writes"] = []
            name, parts = step["name"], spec["multipart"]
            fields = {p["name"]: p["text"] for p in parts}
            if spec["path"].startswith("/upload-raw-blks-api/"):
                for part in parts:
                    key, text = part["filename"], part["text"]
                    require(hashlib.sha1(text.encode()).hexdigest() == key and blocks.setdefault(key, text) == text,
                            "原始块不符")
            elif name in ("commit-existing-blocks", "update-with-existing-block", "long-block-list"):
                filename = fields.get("file_name") or fields["target_file"].lstrip("/")
                text = "".join(blocks[key] for key in json.loads(fields["blockids"]))
                require(len(text.encode()) == int(fields["file_size"]), "块合计大小不符")
                step["writes"].append({"name": filename, "text": text, "mtime": None})
            elif name in ("first-chunk-new-mtime", "ajax-first", "update-first", "handoff-first"):
                starts[parts[-1]["filename"]] = fields["file"]
            elif name in ("finish-upload", "ajax-finish", "update-finish", "c-handoff-finish"):
                filename = parts[-1]["filename"]
                text = starts.pop(filename) + fields["file"]
                stamp = int(datetime.fromisoformat(fields["last_modify"]).timestamp()) if "last_modify" in fields else None
                require(len(text.encode()) == 8, "续传合计大小不符")
                step["writes"].append({"name": filename, "text": text, "mtime": stamp})
    require(not starts, "存在未续写的首片")


def plan():
    manifest = cc.frozen("v7/manifest.json", MANIFEST)
    profile = cc.frozen("v7/blocks.json", BLOCKS)["profiles"][PROFILE]
    history = cc.frozen("v7/blocks.expected.json", HISTORY)[PROFILE]
    require(manifest["v2_manifest_sha256"] == base.data.MANIFEST and profile["snapshot"] == "permissions"
            and profile["management"] and [len(profile[p]) for p in ("c_setup", *PHASES)] == [1, 30, 6, 3],
            "v7 分块快照、管理模式或步骤数不符")
    for phase in ("c_setup", *PHASES):
        for step, answer in zip(profile[phase], history[phase], strict=True):
            require(step["name"] == answer["name"] and ("http" in step) == ("http" in answer),
                    "冻结步骤与历史记录错位")
            step["history"] = answer
    supplement(profile)
    publications(profile)
    return profile
