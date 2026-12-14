# /// script
# requires-python = ">=3.12"
# dependencies = []
# ///
"""在 v2 各自独立的服务、缓存和 Seahub 实例中验证真实登录和目录访问。"""

import argparse
from contextlib import contextmanager
import importlib
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import ModuleType, SimpleNamespace

sys.dont_write_bytecode = True
HERE = Path(__file__).resolve().parent
RUNTIME = HERE.parent / "environments/rust"
build = SimpleNamespace(**runpy.run_path(str(RUNTIME / "build_seahub.py")))
share = SimpleNamespace(**runpy.run_path(str(HERE / "share_read_fixture.py")))
data, cc, require = share.data, share.cc, share.require
BASELINE = "b231336e324a309284af8a3923789e498ae20bb8"
LIVE_BASELINE = "07ffde572415eddd991df11ed56a505b7859c89f"
PROBE = HERE / "seahub_probe.py"
SNAPSHOTS = ("granted", "revoked")


def verify(payload, actual, expected):
    require(actual["backend"] == payload["backend"] and actual["snapshot"] == payload["snapshot"]
            and actual["pid"] == actual["peer_pid"] == payload["pid"]
            and actual["client"] == share.CLIENT and actual["python"] == "3.12.12",
            "用户请求连接的核心、快照、原客户端或解释器不符")
    pids = {actual[key] for key in ("pid", "hub_pid", "redis_pid")}
    require(len(pids) == 3 and all(type(p) is int and p > 0 for p in pids), "服务进程证据不完整")
    allowed = 9 if payload["snapshot"] == "granted" else 6
    counts = {"login": 4, "account": 4, "directory": 12, "allowed": allowed, "denied": 12 - allowed}
    require(actual["counts"] == counts and actual["effects"] == {"accounts": 4, "credentials": 4},
            "登录、目录或 Seahub 数据库计数不符")
    require(len(expected) == 20 and actual["cases"] == expected, "实际 HTTP 结果不符")


def run_copy(api, backend, root, db, snapshot, factory, programs, image, expected):
    before = data.database(api, root, db)
    storage = data.storage(api, root)
    with TemporaryDirectory(prefix="seahub-stop-") as tmp:
        dest = Path(tmp)
        make = api.CServer if factory is None else factory
        with make(root, db) as server:
            process = share.identify(api, server, backend, db, factory is None, programs)
            require(server.evidence["image"] == image, "使用了不同的 Seahub 镜像")
            cc.connect(api, server)
            payload = {"pid": process["pid"], "backend": backend, "snapshot": snapshot}
            actual = server.run(PROBE, payload, timeout=240)
            verify(payload, actual, expected)
            process.update({key: actual[key] for key in ("peer_pid", "hub_pid", "redis_pid")})
            server.stop_and_export(dest)
        require(data.storage(api, dest) == storage, "目录浏览改变了存储对象")
        require(data.database(api, dest, db) == before, "登录或浏览改变了服务端业务库")
    return {
        "processes": [process], "cases": actual["cases"], "input_sha256": api.digest([before, storage]),
        "counts": actual["counts"], "effects": actual["effects"],
        **({"mysql_uuid": db.query("SELECT @@server_uuid")} if db is not None else {}),
    }


def run(api, backend, image, candidate=None, *, sql_dir=None):
    require(backend in ("sqlite", "mysql") and api.REVISION == build.C == share.REVISION,
            "服务端提交或后端不符")
    expected = runpy.run_path(str(PROBE))["expected_cases"]
    programs, reports = {}, {}
    for snapshot in SNAPSHOTS:
        copies = []
        with TemporaryDirectory(prefix="seahub-v2-") as tmp:
            root = Path(tmp)
            dump, source = data.prepare(api, backend, root, snapshot, sql_dir)
            for factory in ([None, None] if candidate is None else [None, None, candidate]):
                with cc.sandbox(api, dump) as db:
                    if db is not None:
                        db.restore(dump)
                        require(api.docker("inspect", "--format", "{{.Image}}", db.container_id)
                                == source["mysql_image"], "MySQL 还原实例版本不一致")
                    copies.append(run_copy(api, backend, root, db, snapshot, factory, programs,
                                           image, expected(snapshot)))
        digest = cc.compare(api, copies, {"backend": backend, "container": None})
        reports[snapshot] = {
            "sha256": digest, "source": source, "cases": copies[0]["cases"],
            "counts": copies[0]["counts"], "effects": copies[0]["effects"],
            "instances": [{k: v for k, v in item.items() if k not in ("cases", "counts", "effects")}
                          for item in copies],
        }
    return {
        "backend": backend, "candidate_checked": candidate is not None, "c_revision": api.REVISION,
        "client": share.CLIENT, "programs": programs, "profiles": reports,
        "calls": sum(len(profile["cases"]) for profile in reports.values()),
    }


@contextmanager
def baseline(server_repo, root, image, *, live_download=False):
    """每次运行独立加载锁定启动器，限定测试镜像只对该副本生效。"""
    revision = LIVE_BASELINE if live_download else BASELINE
    archive = root / "baseline.tar"
    subprocess.run(["git", "-C", server_repo, "--no-replace-objects", "archive", "--format=tar",
                    "--output", archive, "--prefix=baseline/", revision + ":ci/baseline"], check=True)
    subprocess.run(["tar", "-xf", archive, "-C", root], check=True)
    name = "_seahub_" + root.name.replace("-", "_")
    package = ModuleType(name)
    package.__path__ = [str(root / "baseline")]
    require(name not in sys.modules, "启动器模块名冲突")
    sys.modules[name] = package
    try:
        api = importlib.import_module(name + ".replay")
        source = importlib.import_module(name + ".build_c")
        source.IMAGE = image
        sql_dir = root / "mysql"
        source.export(server_repo / "repos/seafile-server", f"{build.C}:scripts/sql/mysql", sql_dir)
        yield api, sql_dir
    finally:
        for key in list(sys.modules):
            if key == name or key.startswith(name + "."):
                del sys.modules[key]


def run_live_suite(argv, description, kind, run, launcher, *, image_provider=None):
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--backend", choices=("sqlite", "mysql", "both"), default="both")
    parser.add_argument("--server-repo", type=Path, help="Rust 主工作树")
    parser.add_argument("--candidate", type=Path, help="已构建的 Linux seaf-server，省略时仅作 C 自比")
    args = parser.parse_args(argv)
    server_repo = args.server_repo or build.checkout_root().parent / "seafile-server-rs"
    image = (image_provider or build.checked_image)()
    backends = ("sqlite", "mysql") if args.backend == "both" else (args.backend,)
    with TemporaryDirectory(prefix="hub-launcher-") as tmp, \
            launcher(server_repo, Path(tmp), image, live_download=True) as (api, sql_dir):
        candidate = None
        if args.candidate is not None:
            server_class = runpy.run_path(str(RUNTIME / "read_server.py"))["ReadServer"]

            def candidate(path, db, *, web_profile=None):
                mysql = {"mysql_id": db.container_id, "mysql_env": db.env} if db is not None else {}
                return server_class(path, args.candidate, image, web_profile=web_profile, **mysql)

        results = {b: run(api, b, image, candidate, sql_dir=sql_dir) for b in backends}
        if args.candidate is not None:
            require(all(r["programs"]["candidate"] == api.file_sha256(args.candidate) for r in results.values()),
                    "候选产物摘要不符")
        print(api.canonical({
            "kind": kind, "both_backends": args.backend == "both", "results": results,
            "baseline": LIVE_BASELINE, "seahub": build.HUB, "requirements": build.LOCK, "image": image,
        }))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--backend", choices=("sqlite", "mysql", "both"), default="both")
    parser.add_argument("--candidate", type=Path, help="已构建的 Linux seaf-server，省略时仅作 C 自比")
    parser.add_argument("--server-repo", type=Path, help="Rust 主工作树，默认取兼容仓库的相邻检出")
    args = parser.parse_args(argv)
    server_repo = args.server_repo or build.checkout_root().parent / "seafile-server-rs"
    backends = ("sqlite", "mysql") if args.backend == "both" else (args.backend,)
    image = build.checked_image()
    with TemporaryDirectory(prefix="seahub-baseline-") as tmp, \
            baseline(server_repo, Path(tmp), image) as (api, sql_dir):
        candidate = None
        if args.candidate is not None:
            server_class = runpy.run_path(str(RUNTIME / "read_server.py"))["ReadServer"]

            def candidate(path, db):
                mysql = {"mysql_id": db.container_id, "mysql_env": db.env} if db is not None else {}
                return server_class(path, args.candidate, image, **mysql)

        results = {b: run(api, b, image, candidate, sql_dir=sql_dir) for b in backends}
        if args.candidate is not None:
            require(all(r["programs"]["candidate"] == api.file_sha256(args.candidate) for r in results.values()),
                    "候选产物摘要不符")
        print(api.canonical({
            "kind": "seahub", "both_backends": args.backend == "both", "results": results,
            "baseline": BASELINE, "seahub": build.HUB, "requirements": build.LOCK, "image": image,
        }))


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        sys.exit(f"Seahub 实测失败，{exc}")
