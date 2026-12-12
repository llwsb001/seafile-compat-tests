# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""在已核对的原版 C 上添加独立的 Seahub 测试运行环境。"""

import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[2]
BASE = "seafile-rs-c:6b13248"
IMAGE = "seafile-rs-seahub:62ab79b-6b13248"
C = "6b13248efe65bf743883998050197dd80839843b"
HUB = "62ab79b210c45c77c32f3fc0d7eeaf68c710f5ab"
LOCK = "521fd96ec4cbec9d19f789d07f0bf7f49e29cd5a90f3fe2d6217346018b326f1"
FIXTURE = "0453febd39be0f9a80de696a6b7098b29fab6c71"


def checkout_root():
    raw = subprocess.check_output(["git", "worktree", "list", "--porcelain", "-z"], cwd=ROOT)
    return Path(raw.split(b"\0", 1)[0].removeprefix(b"worktree ").decode())


def inspect(image):
    line = subprocess.check_output([
        "docker", "image", "inspect", "--format", "{{.Id}} {{json .Config.Labels}}", image,
    ], text=True)
    image_id, labels = line.strip().split(" ", 1)
    labels = json.loads(labels)
    if labels.get("org.opencontainers.image.revision") != C:
        raise ValueError("镜像没有使用锁定的 C 基线")
    return image_id, labels


def checked_image():
    base_id, _ = inspect(BASE)
    image_id, labels = inspect(IMAGE)
    expected = {"seahub": HUB, "base": base_id, "requirements": LOCK}
    if any(labels.get("org.seafile.test." + k) != v for k, v in expected.items()):
        raise ValueError("测试镜像与本机 C 基线、Seahub 或依赖锁不一致")
    return image_id


def prepare(parent, context):
    lock = subprocess.check_output(["git", "-C", parent, "--no-replace-objects", "cat-file", "blob",
                                    f"{FIXTURE}:fixtures/v7/seahub-requirements.lock"])
    if hashlib.sha256(lock).hexdigest() != LOCK:
        raise ValueError("v7 Seahub 依赖锁发生变化")
    (context / "requirements.lock").write_bytes(lock)
    archive = context.parent / "seahub.tar"
    subprocess.run(["git", "-C", parent.parent / "seahub", "--no-replace-objects", "archive",
                    "--format=tar", "--output", archive, "--prefix=seahub/", HUB], check=True)
    subprocess.run(["tar", "-xf", archive, "-C", context], check=True)


def main():
    base_id, _ = inspect(BASE)
    with TemporaryDirectory(prefix="seahub-runtime-") as tmp:
        context = Path(tmp) / "build"
        context.mkdir()
        prepare(checkout_root(), context)
        subprocess.run([
            "docker", "build", "--pull=false", "--progress=plain", "-f", ROOT / "ci/RustSeahub.Dockerfile",
            "--build-arg", f"HUB_REVISION={HUB}", "--build-arg", f"BASE_ID={base_id}",
            "--build-arg", f"REQUIREMENTS={LOCK}", "-t", IMAGE, context,
        ], check=True)
    print(checked_image())


if __name__ == "__main__":
    main()
