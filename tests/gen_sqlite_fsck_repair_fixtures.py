#!/usr/bin/env python3
"""Generate stopped SQLite repair, object-write failure and commit-lock copies."""

import hashlib
import json
from pathlib import Path
import sqlite3
import tarfile
import tempfile
import zlib

from gen_sqlite_fsck_fixtures import CREATOR, DATA, REPO, archive, encoded, line, no_line, object_path, sha1, step


def main():
    fixtures = Path(__file__).resolve().parent.parent / "fixtures" / "v8"
    target = fixtures / "repair"
    target.mkdir(exist_ok=True)
    with tarfile.open(fixtures / "maintenance" / "fsck-healthy.tar.gz", "r:gz") as tar:
        overlay = {member.name: tar.extractfile(member).read() for member in tar.getmembers() if member.isfile()}
    head_path, head = next((path, json.loads(data)) for path, data in overlay.items()
                           if f"commits/{REPO}/" in path)
    root_path = object_path("fs", REPO, head["root_id"])
    root = json.loads(zlib.decompress(overlay[root_path]))
    docs = next(entry for entry in root["dirents"] if entry["name"] == "docs")
    docs_path = object_path("fs", REPO, docs["id"])
    file = json.loads(zlib.decompress(overlay[docs_path]))["dirents"][0]
    block_id = sha1(DATA[0])
    block_path = object_path("blocks", REPO, block_id)

    with tempfile.TemporaryDirectory() as temp:
        db_path = Path(temp) / "seafile.db"
        db_path.write_bytes(overlay["data/seafile.db"])
        with sqlite3.connect(db_path) as db:
            db.execute("INSERT INTO RepoUserToken(repo_id, email, token) VALUES (?, ?, ?)",
                       (REPO, "owner@example.test", "b" * 40))
            db.execute("INSERT INTO RepoTokenPeerInfo(token, peer_id, peer_name) VALUES (?, ?, ?)",
                       ("b" * 40, "c" * 40, "repair fixture"))
        token_db = db_path.read_bytes()

    profiles = {}

    def profile(name, steps, source, remove=(), takeover=None):
        value = {"snapshot": "permissions", "repo": REPO, "steps": steps}
        archive_name = f"repair/{name}.tar.gz"
        path = target / f"{name}.tar.gz"
        archive(path, source)
        value["archive"] = {"path": archive_name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if remove:
            value["remove"] = list(remove)
        if takeover is not None:
            value["takeover_file"] = takeover
        profiles[name] = value

    def repair(name, output, **settings):
        return step(name, ["--repair", REPO], output, **settings)

    finished = line(f"Fsck finished for repo {REPO[:8]}.")
    advanced = {"stdout": rf"(Update repo {REPO[:8]} status to commit) [0-9a-f]{{8}}\."}
    rechecked = {"finish": finished, "no_damage": no_line(" is damaged"), "no_update": no_line("Update repo ")}
    repeated = repair("repeat-repair", rechecked)
    checked = step("new-process-check", [REPO], rechecked)
    file_damage = line(f"Repo[{REPO[:8]}] file /docs/multi.txt({file['id'][:8]}) is damaged, recreate an empty file.")
    dir_damage = line(f"Repo[{REPO[:8]}] dir /docs/({docs['id'][:8]}) is damaged, recreate an empty dir.")
    token_overlay = overlay | {"data/seafile.db": token_db}

    profile("missing-block", [
        repair("replace-file", {"empty_file": file_damage, "update": advanced}), repeated, checked,
    ], token_overlay, [block_path], takeover="/docs/multi.txt")
    profile("corrupt-block", [
        step("shallow-preserves-bad-block", ["-s", "-r", REPO], rechecked),
        repair("remove-bad-block", {
            "empty_file": file_damage, "update": advanced,
            "bad_block": line(f"Repo[{REPO[:8]}] block {block_id} is damaged, remove it."),
        }), repeated,
    ], token_overlay | {block_path: b"damaged block\n"})
    profile("missing-dir", [
        repair("replace-dir", {"empty_dir": dir_damage, "update": advanced}), repeated, checked,
    ], token_overlay, [docs_path], takeover="/blank.txt")
    profile("missing-head", [
        repair("restore-fallback", {
            "bad_head": line(f"Repo {REPO[:8]} HEAD commit is damaged"),
            "update": advanced,
        }), repeated, checked,
    ], token_overlay, [head_path], takeover="")
    profile("no-usable-commit", [
        repair("leave-head-unmodified", {
            "no_fallback": line(f"No available commits for repo {REPO[:8]}, can't be repaired."),
            "no_update": no_line("Update repo "),
        }),
    ], token_overlay, [head_path, object_path("commits", REPO, head["parent_id"])])

    docs["id"] = CREATOR
    replacement = sha1(encoded(root))
    fs_write_collision = object_path("fs", REPO, replacement).rsplit("/", 1)[0]
    if any(path.startswith(fs_write_collision + "/") for path in overlay):
        raise ValueError("object-write fault collides with the original FS shard")
    profile("object-write-failed", [
        repair("retain-branch-and-tokens", {"fs_error": line("failed to save dir"), "no_update": no_line("Update repo ")}),
    ], token_overlay | {fs_write_collision: b"this path must be an FS shard directory\n"}, [docs_path])
    profile("sqlite-commit-failed", [
        repair("hold-read-lock", {"commit_error": line(f"Failed to update repo {REPO[:8]} status to commit"),
                                 "no_update": no_line("Update repo ")}, hold_sqlite_read_lock=True),
        repair("retry", {"empty_dir": dir_damage, "update": advanced}), repeated,
    ], overlay, [docs_path], takeover="/blank.txt")

    (target / "fsck-repair.json").write_text(json.dumps({"profiles": profiles}, ensure_ascii=False, indent=2) + "\n",
                                             encoding="utf-8")


if __name__ == "__main__":
    main()
