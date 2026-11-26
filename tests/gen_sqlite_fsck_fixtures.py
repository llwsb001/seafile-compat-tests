#!/usr/bin/env python3
"""Generate the deterministic v8 read-only fsck overlays from the frozen v2 database."""

import gzip
import hashlib
import io
import json
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import tarfile
import tempfile
import zlib


REPO = "2526f1ca-635b-4eb4-baf3-0db7fc20ff77"
LEGACY = "0abbbe55-c591-46ff-9d59-b79035a6aed8"
VIRTUAL = "daa1e795-8e28-439a-956c-ee6eb953ae57"
EMPTY_REPO = "e07c30b2-3223-4267-b39c-bdf69e2affe3"
EMPTY_COMMIT = "0d5a4a4ac612380c2cb25b9b3347ee780fc75ab9"
OWNER = "owner@example.test"
CREATOR = "0" * 40
TIME = 1700000000
FILE_MODE = 0o100644
DIR_MODE = 0o040755
DATA = (b"first block\n", b"second block\n")


def sha1(data):
    return hashlib.sha1(data).hexdigest()


def encoded(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False).encode()


def object_path(kind, repo, object_id):
    return f"data/storage/{kind}/{repo}/{object_id[:2]}/{object_id[2:]}"


def add_fs(overlay, repo, metadata):
    raw = encoded(metadata)
    object_id = sha1(raw)
    overlay[object_path("fs", repo, object_id)] = zlib.compress(raw)
    return object_id


def add_commit(overlay, repo, root, timestamp, name, desc, parent, version=1):
    object_id = sha1(
        b"\0".join([root.encode(), CREATOR.encode(), OWNER.encode(), desc.encode(), b""])
        + struct.pack(">Q", timestamp)
    )
    overlay[object_path("commits", repo, object_id)] = encoded({
        "commit_id": object_id, "root_id": root, "repo_id": repo, "repo_name": name,
        "repo_desc": "synthetic maintenance sample", "creator_name": OWNER, "creator": CREATOR,
        "description": desc, "ctime": timestamp, "parent_id": parent, "second_parent_id": None,
        "version": version, "client_version": "8.0.0-test",
    })
    return object_id


def archive(path, overlay):
    with path.open("wb") as stream, gzip.GzipFile(filename="", mode="wb", fileobj=stream, mtime=0) as zipped:
        with tarfile.open(fileobj=zipped, mode="w") as tar:
            for name, payload in sorted(overlay.items()):
                member = tarfile.TarInfo(name)
                member.size = len(payload)
                member.mode = 0o644
                tar.addfile(member, io.BytesIO(payload))


def step(name, args, output, exit_code=0, **kwargs):
    return {"name": name, "cli": "fsck", "args": args, "exit_code": exit_code, "output": output, **kwargs}


def line(text, channel="stdout"):
    return {channel: f"({re.escape(text)})"}


def no_line(text):
    return {"stdout": re.escape(text), "absent": True}


def main():
    fixtures = Path(__file__).resolve().parent.parent / "fixtures"
    target = fixtures / "v8" / "maintenance"
    target.mkdir(parents=True, exist_ok=True)
    base_db = fixtures / "v2" / "db" / "granted" / "seafile.db"
    profiles = {}

    def profile(name, steps, overlay=None, remove=()):
        value = {"snapshot": "permissions", "steps": steps}
        if overlay is not None:
            archive_name = f"maintenance/fsck-{name}.tar.gz"
            path = target / Path(archive_name).name
            archive(path, overlay)
            value["archive"] = {"path": archive_name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if remove:
            value["remove"] = list(remove)
        profiles[name] = value

    def database(head, legacy_head):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "seafile.db"
            shutil.copyfile(base_db, path)
            with sqlite3.connect(path) as db:
                db.executemany("UPDATE Branch SET commit_id = ? WHERE repo_id = ? AND name = 'master'",
                               [(head, REPO), (legacy_head, LEGACY)])
            return path.read_bytes()

    overlay = {}
    for payload in DATA:
        overlay[object_path("blocks", REPO, sha1(payload))] = payload
    block_path = object_path("blocks", REPO, sha1(DATA[0]))
    size = sum(map(len, DATA))
    file_id = add_fs(overlay, REPO, {"version": 1, "type": 1, "size": size, "block_ids": [sha1(x) for x in DATA]})
    file_path = object_path("fs", REPO, file_id)

    def root_for_size(file_size):
        child = add_fs(overlay, REPO, {"version": 1, "type": 3, "dirents": [
            {"name": "multi.txt", "mode": FILE_MODE, "id": file_id,
             "mtime": TIME, "modifier": OWNER, "size": file_size},
        ]})
        root = add_fs(overlay, REPO, {"version": 1, "type": 3, "dirents": [
            {"name": "docs", "mode": DIR_MODE, "id": child, "mtime": TIME},
            {"name": "blank.txt", "mode": FILE_MODE, "id": CREATOR,
             "mtime": TIME, "modifier": OWNER, "size": 0},
        ]})
        return child, root

    dir_id, root_id = root_for_size(size)
    dir_path = object_path("fs", REPO, dir_id)
    root_path = object_path("fs", REPO, root_id)
    head = add_commit(overlay, REPO, root_id, TIME, "fsck sample", "put multi.txt", EMPTY_COMMIT)
    head_path = object_path("commits", REPO, head)
    legacy_block = b"legacy FS metadata\n"
    legacy_block_id = sha1(legacy_block)
    legacy_file_id = sha1(bytes.fromhex(legacy_block_id))
    legacy_root_id = sha1(legacy_file_id.encode() + b"legacy.txt" + struct.pack("<I", FILE_MODE))
    overlay[object_path("blocks", LEGACY, legacy_block_id)] = legacy_block
    overlay[object_path("fs", LEGACY, legacy_file_id)] = struct.pack(">IQ", 1, len(legacy_block)) + bytes.fromhex(legacy_block_id)
    overlay[object_path("fs", LEGACY, legacy_root_id)] = (
        struct.pack(">II", 3, FILE_MODE) + legacy_file_id.encode() + struct.pack(">I", len(b"legacy.txt")) + b"legacy.txt"
    )
    legacy_head = add_commit(overlay, LEGACY, legacy_root_id, TIME, "legacy fsck sample", "put legacy.txt", None, version=0)
    overlay["data/seafile.db"] = database(head, legacy_head)

    check = line(f"Checking file system integrity of repo fsck sample({REPO[:8]})...")
    finish = line(f"Fsck finished for repo {REPO[:8]}.")
    damage = line(f"Repo[{REPO[:8]}] file /docs/multi.txt({file_id[:8]}) is damaged.")
    dir_damage = line(f"Repo[{REPO[:8]}] dir /docs/({dir_id[:8]}) is damaged.")
    found_old = {"stdout": rf"Find available commit ({EMPTY_COMMIT[:8]})\(created at .*\) for repo {REPO[:8]}\."}
    head_damage = line(f"Repo {REPO[:8]} HEAD commit is damaged, need to restore to an old version.")
    no_damage = no_line(" is damaged")
    def run_repo(repo):
        return line(f"Running fsck for repo {repo}.")

    profile("healthy", [
        step("explicit", [REPO], {"check": check, "finish": finish, "no_damage": no_damage}),
        step("legacy", [LEGACY], {"check": line(f"Checking file system integrity of repo legacy fsck sample({LEGACY[:8]})..."),
                                  "finish": line(f"Fsck finished for repo {LEGACY[:8]}."), "no_damage": no_damage}),
        step("virtual", [VIRTUAL], {"check": {"stdout": rf"Checking file system integrity of repo .+\(({VIRTUAL[:8]})\)"},
                                    "no_damage": no_damage}),
        step("threaded-explicit", [REPO, LEGACY, "-t", "2"], {
            "source": run_repo(REPO), "legacy": run_repo(LEGACY),
            "no_virtual": no_line(f"Running fsck for repo {VIRTUAL}."),
        }),
        step("prefix-overrides-explicit", [LEGACY, "--id-prefix", REPO[:6], "--threads", "2"], {
            "source": run_repo(REPO), "no_legacy": no_line(f"Running fsck for repo {LEGACY}."),
        }),
        step("prefix-no-match", ["-i", "ffffffffff"], {"none": no_line("Running fsck for repo ")}),
        step("all-active", [], {
            "all": {"stdout": r"Running fsck for repo [0-9a-f-]{36}\.", "count": 12},
        }),
        step("invalid-repo", ["bogus"], {"invalid": line("Invalid repo id bogus.")}),
        step("unknown-repo", ["00000000-0000-0000-0000-000000000000"], {
            "absent": line("Repo 00000000 doesn't exist."),
        }),
        step("missing-config", [REPO], {"failed": line("Failed to create seafile session")},
             exit_code=1, config_dirs={"central": "unavailable-conf"}),
        step("help", ["--help"], {"usage": line("usage: seaf-fsck", "stderr")}),
        step("unknown-option", ["--unknown-option"], {"usage": line("usage: seaf-fsck", "stderr")}, exit_code=255),
    ], overlay)

    profile("block-missing", [
        step("full", [REPO], {"missing": line(f"Repo[{REPO[:8]}] block {REPO}:{sha1(DATA[0])} is missing."), "damage": damage}),
        step("shallow", ["--shallow", REPO], {"missing": line(f" block {REPO}:{sha1(DATA[0])} is missing."), "damage": damage}),
    ], overlay, [block_path])
    profile("block-corrupt", [
        step("full", [REPO], {"damage": damage, "block": line(f"Repo[{REPO[:8]}] block {sha1(DATA[0])} is damaged.")}),
        step("shallow", ["-s", REPO], {"finish": finish, "no_damage": no_damage}),
    ], overlay | {block_path: b"corrupt block\n"})

    profile("file-missing", [step("full", [REPO], {"missing": line(f"File {file_id} is missing."), "damage": damage})],
            overlay, [file_path])
    # Keep valid zlib and file metadata under the wrong ID so a syntax-only check would pass.
    wrong_metadata = encoded({"version": 1, "type": 1, "size": size + 1, "block_ids": [sha1(x) for x in DATA]})
    profile("file-corrupt", [step("shallow", ["-s", REPO], {"damage": damage})],
            overlay | {file_path: zlib.compress(wrong_metadata)})
    profile("dir-missing", [step("full", [REPO], {"missing": line(f"Dir {dir_id} is missing."), "damage": dir_damage})],
            overlay, [dir_path])
    profile("dir-corrupt", [step("shallow", ["--shallow", REPO], {"damage": dir_damage})],
            overlay | {dir_path: b"damaged directory\n"})
    profile("root-missing", [step("full", [REPO], {
        "missing": line(f"Dir {root_id} is missing."), "head": head_damage, "fallback": found_old,
    })], overlay, [root_path])
    profile("root-corrupt", [step("full", [REPO], {"head": head_damage, "fallback": found_old})],
            overlay | {root_path: b"damaged root\n"})
    profile("commit-missing", [step("full", [REPO], {
        "missing": line(f"Commit {head} is missing"), "head": head_damage, "fallback": found_old,
    })], overlay, [head_path])
    profile("commit-corrupt", [step("full", [REPO], {
        "missing": line(f"Commit {head} is missing"), "head": head_damage, "fallback": found_old,
    })], overlay | {head_path: b"damaged commit\n"})

    no_parent = "de0854064d908ced56373313423f31d2461b0dcc"
    profile("no-usable-commit", [step("full", [EMPTY_REPO], {
        "missing": line(f"Commit {no_parent} is missing"),
        "no_fallback": line(f"No available commits for repo {EMPTY_REPO[:8]}, can't be repaired."),
        "no_check": no_line("Checking file system integrity"),
    })], None, [object_path("commits", EMPTY_REPO, no_parent)])

    _, mismatch_root = root_for_size(size + 7)
    mismatch_commit = add_commit(overlay, REPO, mismatch_root, TIME + 1, "fsck sample", "put incorrect size", EMPTY_COMMIT)
    mismatch_tip = add_commit(overlay, REPO, mismatch_root, TIME + 2, "fsck sample", "keep incorrect size", mismatch_commit)
    overlay["data/seafile.db"] = database(mismatch_tip, legacy_head)
    size_text = f"Repo[{REPO}] file /docs/multi.txt is damaged, as its size does not match the expected value."
    profile("file-size", [
        step("without-flag", [REPO], {"check": check, "no_size_error": no_line(size_text)}),
        step("with-long-flag", ["--check-file-size", REPO], {
            "mismatch": line(size_text), "first_commit": line(f"(commit id is {mismatch_commit})"),
        }),
        step("shallow-and-size", ["-s", "-S", REPO], {"mismatch": line(size_text)}),
    ], overlay)

    (target / "fsck-check.json").write_text(json.dumps({"profiles": profiles}, ensure_ascii=False, indent=2) + "\n")


if __name__ == "__main__":
    main()
