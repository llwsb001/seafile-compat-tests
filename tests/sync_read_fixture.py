"""用同端两份锁定原版核实同步读取、重启及原版接管，再与可选候选比较。"""

import argparse
import hashlib
from pathlib import Path
import runpy
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
plans = SimpleNamespace(**runpy.run_path(str(HERE / "sync_read_plan.py")))
access = SimpleNamespace(**runpy.run_path(str(HERE / "sync_access_fixture.py")))
download = SimpleNamespace(**runpy.run_path(str(HERE / "web_download_fixture.py")))
base, cc, require = plans.base, plans.cc, plans.require
data, share, rows, PHASES = access.data, access.share, access.rows, access.PHASES


def check_seed(root, db_rows, symbols, encrypted):
    if not encrypted:
        repo = symbols["origin"]
        head = rows.target(db_rows, "Branch", repo)[3]
        commit = base.objects.commit(root, repo, head)
        require(len(db_rows["Repo"]) == 12 and head == symbols["origin_head"]
                and commit["parent_id"] == symbols["origin_parent"] and commit["root_id"] == plans.ROOTS["origin_root"],
                "v2 普通库分支、父提交或根目录不符")
        require(rows.target(db_rows, "VirtualRepo", symbols["virtual"])[2:4] == [repo, "/docs"], "v2 虚拟库映射不符")
        return {}
    repo = symbols["enc"]
    commit = download.tree(root, db_rows, repo, symbols["owner"], 47, 1)
    require(commit["enc_version"] == 2 and commit["commit_id"] == symbols["enc_head"]
            and commit["parent_id"] == symbols["enc_parent"] and commit["root_id"] == symbols["enc_root"],
            "v5 加密库分支、父提交、格式或根目录不符")
    oid = download.entries(root, repo, commit["root_id"])["sealed.txt"]
    (bid, block), = download.file_blocks(root, repo, oid, 47).items()
    require(oid == symbols["enc_file"] and bid == symbols["enc_block"] and len(block) == 48, "密文文件或块不符")
    return {"archive_sha256": plans.ARCHIVE, "ciphertext_sha256": hashlib.sha256(block).hexdigest()}


def prepare(api, backend, tmp, sql_dir, profiles, encrypted):
    tmp.mkdir()
    if encrypted:
        require(download.keys.ARCHIVE == plans.ARCHIVE, "v5 加密归档版本不符")
        root, snapshot, info = download.keys.restore(api, tmp, backend, sql_dir)
        info.pop("v5")
    else:
        root = tmp
        snapshot, info = data.prepare(api, backend, root, "granted", sql_dir)
    spec = profiles[plans.ENC if encrypted else plans.TREE]
    with cc.sandbox(api, snapshot) as db:
        uuid = base.restore(api, db, snapshot, info)
        db_rows, _, _ = rows.sql.stopped(api, root, db)
        info.update(check_seed(root, db_rows, spec["symbols"], encrypted))
        storage, database = data.storage(api, root), share.database(api, root, db)
        info.update(storage=storage, database_sha256=database, input_sha256=api.digest([database, storage]),
                    repo_count=len(db_rows["Repo"]), mysql_uuid=uuid)
    return SimpleNamespace(root=root, snapshot=snapshot, source=info)


def check_trace(api, spec, run):
    access.check_trace(api, spec, run, normalized=True)
    issued = 0
    for phase in PHASES:
        issued += sum(s.get("rpc", [None])[0] == plans.ISSUE for s in spec[phase])
        state = run["stopped"][phase]
        require(state["tokens"] == issued and not state["peers"] and state["storage_sha256"] == run["storage_sha256"],
                "停服后签发、设备或存储与步骤不符")
    require(run["stopped"]["steps"] == run["stopped"]["after_restart"], "重启后停写快照变化")
    for step in run["cases"]:
        name = step["name"]
        if name not in run["http"]:
            continue
        record = run["http"][name]
        if step.get("jwt"):
            lo, hi = record["window"]
            require(spec.get("notification") and step["status"] == 200 and step["route"] == "jwt-token"
                    and lo <= record["jwt_exp"] - 72 * 3600 <= hi, "通知有效期不符")
        else:
            require(record["normalized_sha256"] == step["raw"], f"{name} HTTP 字节变化")


def compare(api, backend, factory, programs, profiles, seeds, runs, containers, issued):
    for name, spec in profiles.items():
        seed = seeds["v5" if name == plans.ENC else "v2"]
        info = seed.source
        read = {"notification": name == plans.NOTIFY, "repo_count": info["repo_count"]}
        with cc.sandbox(api, seed.snapshot) as db:
            uuid = base.restore(api, db, seed.snapshot, info)
            require(not db or uuid != info["mysql_uuid"], "复用了造数实例")
            try:
                run = access.run_profile(api, backend, seed.root, db, uuid, info, factory, programs, name, spec, read=read)
                check_trace(api, spec, run)
            except subprocess.CalledProcessError:
                raise ValueError(f"{backend} 第 {len(runs[name]) + 1} 份 {name} 容器回放失败") from None
            except (ValueError, TimeoutError) as exc:
                raise type(exc)(f"{backend} 第 {len(runs[name]) + 1} 份 {name} 未通过，{exc}") from exc
        for process in run["processes"]:
            require(process["container"] not in containers, "不同服务复用容器")
            containers.add(process["container"])
        for digest in run["issued"].values():
            require(digest not in issued, "不同签发结果相同")
            issued.add(digest)
        copies = runs[name]
        copies.append(run)
        cc.compare(api, copies, {"backend": backend, "container": None})
        require(copies[0]["stopped"] == run["stopped"], "停服后的行、主键或对象与同端原版不同")


def run(api, backend, candidate=None, *, sql_dir=None):
    require(api.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "原版版本或后端不符")
    profiles, programs, containers, issued = plans.plan(), {}, set(), set()
    runs = {name: [] for name in profiles}
    with TemporaryDirectory(prefix="sync-read-") as tmp:
        root = Path(tmp)
        if backend == "mysql" and sql_dir is None:
            sql_dir = base.objects.mysql_scripts(api, root)
        seeds = {v: prepare(api, backend, root / v, sql_dir, profiles, v == "v5") for v in ("v2", "v5")}
        for factory in [None, None] + ([candidate] if candidate is not None else []):
            compare(api, backend, factory, programs, profiles, seeds, runs, containers, issued)
        source = {name: seed.source for name, seed in seeds.items()}
        source.update(v2_manifest=data.MANIFEST, v7_manifest=base.MANIFEST,
                      v7_requests=plans.REQUESTS, v7_history=plans.HISTORY)
        return access.summary(api, backend, candidate, programs, source, runs)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--rust-root", required=True, type=Path)
    parser.add_argument("--backend", choices=("sqlite", "mysql", "both"), default="both")
    options = parser.parse_args()
    sys.path.insert(0, str(options.rust_root.resolve() / "ci/baseline"))
    import replay
    backends = ("sqlite", "mysql") if options.backend == "both" else (options.backend,)
    print(replay.canonical({key: run(replay, key) for key in backends}))


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"同步读取双 C 自比未通过，{exc}")
