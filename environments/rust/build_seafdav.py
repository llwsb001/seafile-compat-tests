# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""在已核验的 Seahub 镜像上准备真实 SeafDAV、seafobj 与系统 Python 运行环境。"""

import argparse
import hashlib
from pathlib import Path
import runpy
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
hub = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("build_seahub.py"))))
IMAGE = "seafile-rs-seafdav:1d29df5-65b5bd5-6b13248"
DAV = "1d29df54f8479de960500b1518fafae91c647c4b"
OBJ = "65b5bd58b3ba95eb3e11aec8b76b5b3c22fe83f4"
LOCK = "b1ffc0bb5db5b593a23c51ece6a29ce59d0142f017ef52b38c34303cc0aa81a9"


def checked_image():
    base = hub.checked_image()
    image, labels = hub.inspect(IMAGE)
    expected = {"seafdav": DAV, "seafobj": OBJ, "dav-lock": LOCK, "hub-image": base,
                "seahub": hub.HUB, "requirements": hub.LOCK}
    if any(labels.get("org.seafile.test." + k) != v for k, v in expected.items()):
        raise ValueError("SeafDAV 镜像与本机基线、消费者或依赖锁不一致")
    return image


def prepare(context, source_root=None):
    lock = (ROOT / "ci/sqlite-release-dav-requirements.lock").read_bytes()
    if hashlib.sha256(lock).hexdigest() != LOCK:
        raise ValueError("SeafDAV 依赖锁摘要不符")
    (context / "dav.lock").write_bytes(lock)
    for name, revision in (("seafdav", DAV), ("seafobj", OBJ)):
        repo = (source_root or context.parent) / name
        if source_root is None:
            subprocess.run(["bash", ROOT / "ci/checkout-pinned-source.sh",
                            f"https://github.com/haiwen/{name}.git", revision, repo], check=True)
        # 不打包工作树、构建产物或 .git。即便提供本地检出也只导出锁定提交。
        archive = context.parent / (name + ".tar")
        subprocess.run(["git", "-C", repo, "--no-replace-objects", "archive", "--format=tar",
                        "--output", archive, "--prefix=" + name + "/", revision], check=True)
        subprocess.run(["tar", "-xf", archive, "-C", context], check=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-root", type=Path, help="包含 seafdav 与 seafobj 两个 Git 检出的目录")
    args = parser.parse_args(argv)
    base = hub.checked_image()
    with TemporaryDirectory(prefix="dav-runtime-") as tmp:
        context = Path(tmp) / "build"
        context.mkdir()
        prepare(context, args.source_root)
        subprocess.run([
            "docker", "build", "--pull=false", "--progress=plain", "-f", ROOT / "ci/RustSeafDAV.Dockerfile",
            "--build-arg", f"HUB_IMAGE={base}", "--build-arg", f"DAV_REVISION={DAV}",
            "--build-arg", f"OBJ_REVISION={OBJ}", "--build-arg", f"DAV_LOCK={LOCK}", "-t", IMAGE, context,
        ], check=True)
    print(checked_image())


if __name__ == "__main__":
    main()
