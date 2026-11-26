#!/usr/bin/env python3
"""Generate the v8 fsck export overlays, including ciphertext from v5."""

import hashlib
import json
from pathlib import Path
import re
import tarfile

from gen_sqlite_fsck_fixtures import (
    CREATOR, DATA, DIR_MODE, EMPTY_COMMIT, FILE_MODE, OWNER, REPO, TIME, VIRTUAL,
    add_commit, add_fs, archive, line, no_line, object_path, sha1, step,
)


REPO_NAME = "中文 库"
FOLDER = "中文 文件夹"
FILENAME = "多块 文件.txt"
EMPTY = "空白.txt"
ORIGIN = "f2207773-8420-47d0-8f7c-dd8d7aeb1ea9"
ORIGIN_HEAD = "8e675e96ed1aacdd15b900b76324355b0e6f0398"
ENCRYPTED = "c5015090-0666-46e6-bbd3-718ae2b601b1"
ENCRYPTED_NAME = "Encrypted v2"
UNKNOWN = "00000000-0000-0000-0000-000000000000"


def export_step(name, destination, output, *ids, flag="-E", **kwargs):
    return step(name, [flag, destination, *ids], output, export_output=destination, **kwargs)


def encrypted_objects(fixtures):
    v5 = fixtures / "v5"
    source = v5 / "encryption-data.tar.gz"
    frozen = json.loads((v5 / "encryption.json").read_text(encoding="utf-8"))
    expected = frozen["profiles"]["encrypted-repos-with-management"]["archive"]["sha256"]
    if hashlib.sha256(source.read_bytes()).hexdigest() != expected:
        raise ValueError("v5 encryption overlay digest does not match")
    with tarfile.open(source, "r:gz") as tar:
        chosen = [member for member in tar.getmembers() if member.isfile() and ENCRYPTED in member.name.split("/")]
        return {member.name: tar.extractfile(member).read() for member in chosen}


def add_stable_origin_commit(overlay, fixtures):
    member = object_path("commits", ORIGIN, ORIGIN_HEAD).removeprefix("data/")
    with tarfile.open(fixtures / "v2" / "storage.tar.gz", "r:gz") as archive:
        head = json.load(archive.extractfile(member))
    # All five v2 origin commits share a timestamp. Select the original master
    # tree with a newer commit so physical directory order cannot change it.
    return add_commit(overlay, ORIGIN, head["root_id"], head["ctime"] + 1,
                      head["repo_name"], "Freeze origin tree for full-storage export", ORIGIN_HEAD)


def main():
    fixtures = Path(__file__).resolve().parent.parent / "fixtures"
    target = fixtures / "v8" / "maintenance"
    target.mkdir(parents=True, exist_ok=True)
    profiles = {}

    def profile(name, steps, overlay=None, remove=()):
        value = {"snapshot": "permissions", "steps": steps}
        if overlay is not None:
            archive_name = f"maintenance/fsck-export-{name}.tar.gz"
            path = target / Path(archive_name).name
            archive(path, overlay)
            value["archive"] = {"path": archive_name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
        if remove:
            value["remove"] = list(remove)
        profiles[name] = value

    overlay = {object_path("blocks", REPO, sha1(payload)): payload for payload in DATA}
    block_path = object_path("blocks", REPO, sha1(DATA[1]))
    size = sum(map(len, DATA))
    file_id = add_fs(overlay, REPO, {"version": 1, "type": 1, "size": size, "block_ids": [sha1(x) for x in DATA]})
    file_path = object_path("fs", REPO, file_id)
    child = add_fs(overlay, REPO, {"version": 1, "type": 3, "dirents": [
        {"name": FILENAME, "mode": FILE_MODE, "id": file_id, "mtime": TIME, "modifier": OWNER, "size": size},
    ]})
    root = add_fs(overlay, REPO, {"version": 1, "type": 3, "dirents": [
        {"name": EMPTY, "mode": FILE_MODE, "id": CREATOR, "mtime": TIME, "modifier": OWNER, "size": 0},
        {"name": FOLDER, "mode": DIR_MODE, "id": child, "mtime": TIME},
    ]})
    # SQLite keeps the old head. C export selects the newest commit from disk.
    add_commit(overlay, REPO, root, TIME + 86400 * 365 * 4, REPO_NAME, "export sample", EMPTY_COMMIT)
    root_path = object_path("fs", REPO, root)

    finished = line(f"Finish exporting files for repo {REPO[:8]}.")
    repo_scan = line(f"Scanning available commits for repo {REPO}...")
    path_log = {"stdout": rf"(?<!Failed to )Export file [^\n]*/({re.escape(FOLDER + '/' + FILENAME)})\."}
    empty_log = {"stdout": rf"Export file [^\n]*/({re.escape(EMPTY)})\."}
    failed_file = {"stdout": rf"Failed to export file [^\n]*/({re.escape(FOLDER + '/' + FILENAME)})\."}
    healthy = overlay | {"export-config/seafile.conf": b"[database]\ntype = unused-for-export\n"}
    origin_tip = add_stable_origin_commit(healthy, fixtures)
    profile("healthy", [
        export_step("selected", "selected", {"scan": repo_scan, "finish": finished, "multi": path_log, "empty": empty_log},
                    REPO, flag="--export"),
        export_step("existing-library-directory", "selected", {
            "already_exists": line("Failed to create export dir"),
            "no_finish": no_line(f"Finish exporting files for repo {REPO[:8]}."),
        }, REPO),
        export_step("all-storage-repos", "all", {
            "scan": repo_scan, "finish": finished, "multi": path_log,
            "virtual_scan": line(f"Scanning available commits for repo {VIRTUAL}..."),
            "origin_commit": {"stdout": rf"Find available commit ({origin_tip[:8]})\(created at .+\), will export files from it\."},
        }),
        export_step("prefix-is-ignored", "selected-prefix", {"scan": repo_scan, "finish": finished},
                    REPO, "--id-prefix", "ffffffff"),
        export_step("without-sqlite-config", "without-sqlite", {"finish": finished}, REPO,
                    config_dirs={"central": "export-config"}),
        export_step("destination-is-a-file", "seafile.conf", {"bad_target": line("already exist, but it is not a directory")}, REPO),
    ], healthy)

    profile("missing-block", [
        export_step("drops-partial-file", "recovered", {"failed": failed_file, "empty": empty_log, "finish": finished}, REPO),
    ], overlay, [block_path])
    profile("corrupt-block", [
        export_step("copies-stored-bytes", "recovered", {"multi": path_log, "finish": finished}, REPO),
    ], overlay | {block_path: b"corrupted but readable\n"})
    profile("corrupt-file", [
        export_step("skips-invalid-file", "recovered", {"failed": failed_file, "empty": empty_log, "finish": finished}, REPO),
    ], overlay | {file_path: b"invalid FS metadata\n"})
    profile("corrupt-root", [
        export_step("fallback-empty-commit", "recovered", {
            "fallback": {"stdout": rf"Find available commit ({EMPTY_COMMIT[:8]})\(created at .+\), which is an empty commit"},
            "finish": finished, "no_file": no_line("Export file "),
        }, REPO),
    ], overlay | {root_path: b"invalid root FS metadata\n"})
    profile("encrypted", [
        export_step("skips-real-ciphertext", "recovered", {
            "skipped": line("but the repo is encrypted and has not been exported."),
            "summary": line("The following repos are encrypted and are not exported:"),
            "repo": line(f"{ENCRYPTED}({ENCRYPTED_NAME})"),
            "no_file": no_line("Export file "),
        }, ENCRYPTED),
    ], encrypted_objects(fixtures))
    profile("unavailable", [
        export_step("physical-virtual-storage-missing", "virtual", {
            "failed": line(f"No available commits for repo {VIRTUAL[:8]}, export failed."),
        }, VIRTUAL),
        export_step("invalid-and-unknown-library", "unknown", {
            "invalid": line("Invalid repo id: bogus."),
            "failed": line(f"No available commits for repo {UNKNOWN[:8]}, export failed."),
        }, "bogus", UNKNOWN),
    ])

    (target / "fsck-export.json").write_text(json.dumps({"profiles": profiles}, ensure_ascii=False, indent=2) + "\n",
                                             encoding="utf-8")


if __name__ == "__main__":
    main()
