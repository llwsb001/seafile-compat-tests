"""Load frozen v8 SQLite profiles and prepare independent data copies."""

import json
from pathlib import Path
import re
import tarfile

from compare_permissions import load_scenarios, prepare, read_json, sha256


C_COMMIT = "fa46d4c43a9a23ff2f70acf92c14e6cb28955664"


def load_fixtures(fixtures: Path) -> Path:
    manifest = read_json(fixtures / "manifest.json")
    if manifest["fixture"] != "v8" or manifest["c_commit"] != C_COMMIT:
        raise ValueError("v8 基线版本不匹配")
    v2 = fixtures.parent / "v2"
    if sha256(v2 / "manifest.json") != manifest["v2_manifest_sha256"]:
        raise ValueError("v2 清单 SHA-256 不匹配")
    return v2


def suite_paths(directory: Path, suite: str) -> list[Path]:
    if suite == "all":
        paths = [path for path in sorted(directory.glob("*.json"))
                 if path.name != "manifest.json" and not path.name.endswith(".expected.json")]
        if not paths:
            raise ValueError(f"{directory} 没有可运行的场景组")
        return paths
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]*", suite):
        raise ValueError("需要有效的场景组名称")
    return [directory / f"{suite}.json"]


def relative_path(root: Path, name: str) -> Path:
    path = (root / name).resolve()
    if Path(name).is_absolute() or path == root or not path.is_relative_to(root):
        raise ValueError(f"路径必须在样本目录内：{name}")
    return path


def prepare_copy(fixtures: Path, v2: Path, root: Path, profile: dict) -> None:
    snapshot, _ = load_scenarios(v2, profile["snapshot"])
    prepare(v2, snapshot, root)
    if spec := profile.get("archive"):
        archive = relative_path(fixtures, spec["path"])
        if sha256(archive) != spec["sha256"]:
            raise ValueError(f"v8 归档 SHA-256 不匹配：{archive.name}")
        with tarfile.open(archive, "r:gz") as bundle:
            members = bundle.getmembers()
            if not any(member.isfile() for member in members):
                raise ValueError(f"v8 归档没有文件：{archive.name}")
            if any(not (member.isdir() or member.isfile()) for member in members):
                raise ValueError(f"v8 归档只能含普通文件和目录：{archive.name}")
            bundle.extractall(root, members=members, filter="data")


def record_expected(path: Path, observed: dict) -> None:
    with path.open("x", encoding="utf-8") as output:
        json.dump(observed, output, ensure_ascii=False, indent=2)
        output.write("\n")
