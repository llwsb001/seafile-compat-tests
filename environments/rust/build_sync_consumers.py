# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""从两个锁定 Git 树构建桌面 daemon 和原版通知服务，只向离线构建提供校验过的输入。"""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import runpy
import shlex
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[2]
hub = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("build_seahub.py"))))
IMAGE = "seafile-rs-sync:5826a13-6b13248"
CLIENT = "5826a1330038420204ddde57973f575cff9184ea"
CLIENT_TREE = "b1dcc5c461a28d58fac7caa667b9f01ab4c23362"
NOTIFY_TREE = "d7589ff205b26d7d33aeb313d85d1fb45f3c7e51"
MODULE = "github.com/haiwen/seafile-server/notification-server"
GO = "go1.27.1"
INPUTS = {
    "go.mod": "bfdfac6e0589f97d2ce675a95b41d6b6c32df6fedd1b24a2af3fe017baa285cb",
    "go.sum": "26c5c640af6df6651ae786124dcd923d2e4b82950e168013b6f56af9aa47815d",
}
DESKTOP = "/opt/desktop/bin/seaf-daemon"
NOTIFY = "/opt/consumer/notification-server"
PACKAGES = ["intltool", "libwebsockets-dev", "python3-websocket"]


def output(*args, **kwargs):
    return subprocess.check_output(args, text=True, **kwargs).strip()


def isolated(image, *command):
    return output("docker", "run", "--rm", "--pull=never", "--network", "none", "--entrypoint",
                  command[0], image, *command[1:])


def artifacts(image):
    desktop, notify = isolated(image, "sha256sum", DESKTOP, NOTIFY).splitlines()
    return {"desktop_sha256": desktop.split()[0], "notification_sha256": notify.split()[0]}


def checked_image():
    base = hub.checked_image()
    image, labels = hub.inspect(IMAGE)
    expected = {"desktop": CLIENT, "go": GO, "hub-image": base, "seahub": hub.HUB,
                "requirements": hub.LOCK, "notify": artifacts(image)["notification_sha256"]}
    if any(labels.get("org.seafile.test." + k) != v for k, v in expected.items()):
        raise ValueError("同步镜像、基线、消费者或依赖锁不符")
    return image


def export(repo, revision, tree, dest):
    git = ("git", "-C", repo, "--no-replace-objects")
    if output(*git, "rev-parse", revision) != tree:
        raise ValueError("锁定提交的 Git 树不符")
    archive = dest.parent.parent / (dest.name + ".tar")
    subprocess.run([*git, "archive", "--format=tar", "--output", archive, revision], check=True)
    dest.mkdir()
    subprocess.run(["tar", "-xf", archive, "-C", dest], check=True)


def sources(context, server_repo, client_repo):
    lock = (ROOT / "ci/sqlite-release-runtime.lock").read_text().splitlines()
    if [line for line in lock if line.startswith("readonly SQLITE_RELEASE_CLIENT=")] != [
        f"readonly SQLITE_RELEASE_CLIENT='{CLIENT}'"
    ]:
        raise ValueError("桌面端提交与发行锁不符")
    if client_repo is None:
        client_repo = context.parent / "client"
        subprocess.run(["bash", ROOT / "ci/checkout-pinned-source.sh", "https://github.com/haiwen/seafile.git",
                        CLIENT, client_repo], check=True)
    export(client_repo, CLIENT + "^{tree}", CLIENT_TREE, context / "seafile")
    source = context.parent / "source"
    source.mkdir()
    export(server_repo / "repos/seafile-server", hub.C + ":notification-server", NOTIFY_TREE, source / "notify")
    return source / "notify"


def verify_inputs(source):
    if {name: sha256((source / name).read_bytes()).hexdigest() for name in INPUTS} != INPUTS:
        raise ValueError("原版通知服务 go.mod 或 go.sum 摘要不符")


def build_notification(source, context, arch):
    verify_inputs(source)
    if arch not in ("arm64", "amd64"):
        raise ValueError("未验证的 Linux 目标架构")
    env = {**os.environ, "GOENV": "off", "GOFLAGS": "", "GOOS": "linux", "GOARCH": arch,
           "GOWORK": "off", "CGO_ENABLED": "0", "GOTOOLCHAIN": "local",
           "GOMODCACHE": str(context.parent / "modules"), "GOCACHE": str(context.parent / "cache")}
    binary = context / "notification-server"
    options = {"cwd": source, "env": env}
    if output("go", "env", "GOVERSION", **options) != GO:
        raise ValueError("需要锁定的 " + GO)
    subprocess.run(["go", "build", "-mod=readonly", "-buildvcs=false", "-trimpath", "-o", binary, "."],
                   check=True, **options)
    subprocess.run(["go", "mod", "verify"], check=True, stdout=subprocess.DEVNULL, **options)
    verify_inputs(source)
    first, *lines = output("go", "version", "-m", binary, **options).splitlines()
    expected = {"path\t" + MODULE, "build\tGOARCH=" + arch, "build\tGOOS=linux", "build\tCGO_ENABLED=0"}
    if not first.endswith(": " + GO) or not expected.issubset(line.strip() for line in lines):
        raise ValueError("通知服务工具链、模块或目标不符")
    return sha256(binary.read_bytes()).hexdigest()


def prepare_packages(image, dest):
    """从已锁定镜像内的 APT 索引获取依赖清单。仅在宿主预取并用同一索引的 SHA-256 核对。"""
    dest.mkdir()
    plan = isolated(image, "apt-get", "--print-uris", "-y", "--no-install-recommends", "install", *PACKAGES)
    packages = [shlex.split(line) for line in plan.splitlines() if line.startswith("'")]
    meta = isolated(image, "apt-cache", "show", *(p[1].split("_")[0] for p in packages))
    hashes = dict(re.findall(r"^Filename: (pool/\S+)\n(?:.*\n)*?SHA256: ([0-9a-f]{64})$", meta, re.M))

    def fetch(package):
        url, name, size, _ = package
        path = "pool/" + url.split("/pool/")[1]
        if not url.startswith("https://snapshot.ubuntu.com/ubuntu/") or Path(name).name != name:
            raise ValueError("未锁定的 APT 源或文件名")
        for origin in (url, "https://ports.ubuntu.com/ubuntu-ports/" + path, url):
            try:
                with urlopen(origin, timeout=45) as response:
                    raw = response.read(int(size) + 1)
                if len(raw) != int(size) or sha256(raw).hexdigest() != hashes[path]:
                    raise ValueError("安装包摘要不符")
                (dest / name).write_bytes(raw)
                return
            except OSError:
                continue
        raise ValueError("安装包下载失败 " + name)

    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fetch, packages))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--server-repo", type=Path, help="Rust 主工作树")
    parser.add_argument("--client-repo", type=Path, help="已包含发行锁指定提交的 haiwen/seafile 检出")
    args = parser.parse_args(argv)
    server = args.server_repo or hub.checkout_root().parent / "seafile-server-rs"
    base = hub.checked_image()
    arch = output("docker", "image", "inspect", "--format", "{{.Architecture}}", base)
    with TemporaryDirectory(prefix="sync-consumers-") as tmp:
        context = Path(tmp) / "build"
        context.mkdir()
        source = sources(context, server, args.client_repo)
        notify = build_notification(source, context, arch)
        prepare_packages(base, context / "deb")
        subprocess.run([
            "docker", "build", "--network=none", "--pull=false", "--progress=plain",
            "-f", ROOT / "ci/RustSyncConsumers.Dockerfile", "--build-arg", f"HUB_IMAGE={base}",
            "--build-arg", f"CLIENT={CLIENT}", "--build-arg", f"GO_VERSION={GO}",
            "--build-arg", f"NOTIFY_SHA={notify}", "-t", IMAGE, context,
        ], check=True)
    image = checked_image()
    print(json.dumps({"image": image, "desktop": CLIENT, "notification": hub.C, "go": GO,
                      "go_inputs": INPUTS, **artifacts(image)}, sort_keys=True))


if __name__ == "__main__":
    main()
