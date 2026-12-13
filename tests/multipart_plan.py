"""复用 v7 的建库调用和 23 个步骤。旧响应只用来记录历史差异。"""

from datetime import datetime
from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
base = SimpleNamespace(**runpy.run_path(str(HERE / "zip_tasks_fixture.py")))
cc, require, PHASES, MANIFEST = base.cc, base.require, base.PHASES, base.MANIFEST
PROFILE = "multipart-upload-and-update"
UPLOAD = "7574b20b2a48438891d19082d508605c7920dc3395484ac7ef8252ff0f4b22bf"
HISTORY = "5f9ee31524b0f2e5409b35d83fc7450223df7cf1e4cd5de22d01db2b1e0d34cc"
ISSUE, SYNC = base.web.ISSUE, "seafile_generate_repo_token"
ROUTES = ("upload-api", "upload-aj", "update-api", "update-aj")


def field(name, text):
    return {"name": name, "text": text}


def file(name, text):
    return {**field("file", text), "filename": name}


def post(name, route, parts, *, token=None, error=None, **options):
    alias = token or route.split("-")[0]
    path = "/" + route + "/{" + alias + "}"
    spec = {"method": "POST", "path": path, "multipart": parts, **options}
    return {"name": name, "http": spec, **({"error": error} if error else {})}


def supplement(profile):
    parent = field("parent_dir", "/")
    payload = file("memo.txt", "updated ordinary\n")
    form = [parent, payload]
    target = [field("target_file", "/absent.txt"), payload]
    preflight = [{"name": "options-" + route, "http": {"method": "OPTIONS", "path": "/" + route + "/absent"}}
                 for route in ROUTES]
    # 内嵌 NUL、CRLF 以及近似分隔符。分两次发送，先读出 C 已写入的非空临时文件前缀。
    large = file("stream.bin", "A\0B\r\n" + "0123456789abcdef" * 8192 + "\r\n--sqlite-v7-fixture-form-boun\r\n尾")
    multi = [parent, field("last_modify_list", "2023-09-27T10:18:29Z,\t2023-09-27T10:18:30Z"),
             large, file("plain.txt", "second of two\n")]
    replace = [parent, field("replace", "1"), field("last_modify", "2023-09-27T10:18:31Z")]
    profile["steps"] += [
        *preflight,
        {"name": "no-token", "http": {"method": "POST", "path": "/upload-api/", "multipart": form},
         "error": "no-token"},
        post("wrong-operation", "upload-api", form, token="update", error="wrong-op"),
        post("boundary-omitted", "upload-api", form, headers={"Content-Type": "multipart/form-data"},
             error="boundary"),
        post("parent-omitted", "upload-api", [payload], error="parent"),
        post("file-omitted", "upload-aj", [parent], error="file"),
        post("unknown-parent", "upload-aj", [field("parent_dir", "/absent"), payload], error="unknown-parent"),
        post("invalid-replace", "upload-api", [*form, field("replace", "2")], error="replace"),
        post("no-target-api", "update-api", [payload], error="target"),
        post("no-target-ajax", "update-aj", [payload], error="target-ajax"),
        post("absent-update-api", "update-api", target, error="absent"),
        post("absent-update-ajax", "update-aj", target, error="absent"),
        post("stream-interrupted", "upload-api", multi, stream=True, interrupt_multipart=True),
        post("stream-two-ids", "upload-api", multi, stream=True),
        post("ajax-json-duplicate", "upload-aj", [*replace, file("plain.txt", "ajax duplicate\n")],
             headers={"Accept": "application/json"}, response="json"),
        post("api-replace", "upload-api", [*replace, file("plain.txt", "overwrite\n")],
             query={"ret-json": 1}, response="json"),
    ]
    profile["after_restart"].append(post("expired-on-restart", "upload-api", form, error="expired"))
    profile["after_c_handoff"] += [
        {"name": "read-handoff-file", "rpc": ["seafile_get_file_id_by_path", "$repo", "/memo.txt"],
         "capture": "handoff_file"},
        {"name": "issue-handoff-download",
         "rpc": [ISSUE, "$repo", "$handoff_file", "download", "$owner", 0], "capture": "handoff_download"},
        {"name": "download-handoff-file", "http": {"method": "GET", "path": "/files/{handoff_download}/memo.txt"}},
    ]


def writes(step):
    """按表单原始顺序推导目录变更。HTTP 回执的多文件顺序与此相反。"""
    spec = step["http"]
    if "error" in step or spec.get("interrupt_multipart"):
        return []
    inputs = [p for p in spec["multipart"] if "filename" in p]
    fields = {p["name"]: p["text"] for p in spec["multipart"] if "filename" not in p}
    stamps = fields["last_modify_list"].split(",") if len(inputs) > 1 else [fields.get("last_modify")]
    renamed = {"duplicate-file-is-renamed": "memo (1).txt", "ajax-json-duplicate": "plain (1).txt"}
    out = []
    for part, stamp in zip(inputs, stamps, strict=True):
        name = fields.get("target_file", part["filename"]).lstrip("/")
        out.append({"name": renamed.get(step["name"], name), "text": part["text"],
                    "mtime": int(datetime.fromisoformat(stamp.strip()).timestamp()) if stamp else None})
    return out


def plan():
    manifest = cc.frozen("v7/manifest.json", MANIFEST)
    profile = cc.frozen("v7/upload.json", UPLOAD)["profiles"][PROFILE]
    history = cc.frozen("v7/upload.expected.json", HISTORY)[PROFILE]
    require(manifest["v2_manifest_sha256"] == base.data.MANIFEST and profile["snapshot"] == "permissions"
            and profile["management"] and [len(profile[p]) for p in ("c_setup", *PHASES)] == [1, 16, 3, 4],
            "v7 上传快照、管理模式或步骤数不符")
    for phase in ("c_setup", *PHASES):
        for step, answer in zip(profile[phase], history[phase], strict=True):
            require(step["name"] == answer["name"] and ("http" in step) == ("http" in answer),
                    "冻结步骤与历史记录错位")
            step["history"] = answer
    supplement(profile)
    for phase in PHASES:
        for step in profile[phase]:
            if step.get("http", {}).get("method") == "POST":
                step["writes"] = writes(step)
    return profile
