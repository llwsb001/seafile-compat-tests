"""冻结密文与新建加密库的同端复测。候选只在两份 C 自比一致后运行。"""

from pathlib import Path
import runpy
import shutil
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
fx = SimpleNamespace(**runpy.run_path(str(HERE / "repo_trash_fixture.py")))
share, cc, PHASES, require = fx.share, fx.cc, fx.PHASES, fx.require
data = share.data
PROFILE = "encrypted-repos-with-management"
REQUESTS = "4ef37fa77f4fd498710f9ae9352b14dc8f7711071799304e88288e7384bb9ad7"
EXPECTED = "60bea74b41e242e6d0369bbd5c4141824de0dffda9d20549f33a34e89766b3df"
ARCHIVE = "4315bea79b043485ee0887ee1471db2fd45ac9f7a390c445cdd3cd7ebda12cc4"
GENERATE, CREATE = "generate_magic_and_random_key", "seafile_create_enc_repo"
GET, SET = "seafile_get_decrypt_key", "seafile_set_passwd"
WRITES = ("Repo", "RepoInfo", "RepoHead", "Branch", "RepoOwner")


def repo(group, version):
    return "1788dd4a-813f-49a1-9ce0-662b90e0a" + ("10" if group == "fresh" else "20") + str(version)


def plan(api):
    profile = cc.frozen("v5/encryption.json", REQUESTS)["profiles"][PROFILE]
    expected = cc.frozen("v5/encryption.expected.json", EXPECTED)[PROFILE]
    symbols = profile["symbols"]
    steps = {phase: [] for phase in ("c_setup", *PHASES)}
    for phase in PHASES[:2]:
        for item, want in zip(profile[phase], expected[phase], strict=True):
            require(item["name"] == want["name"], "冻结步骤名称不符")
            steps[phase].append({**cc.substitute(item, symbols), "expected": want,
                                 "frozen": True, "request_id": api.digest(item["request"])})
    require([len(steps[p]) for p in PHASES[:2]] == [65, 5], "冻结加密样本缺失")

    def add(phase, name, request, result=0, **fields):
        raw = result if isinstance(result, dict) else {"ret": result}
        decoded = {"error": raw["err_msg"]} if "err_msg" in raw else raw
        resolved = [cc.substitute(v, symbols) if v in ("$password", "$owner") else v for v in request]
        steps[phase].append({"name": phase + "-" + name, "request": resolved,
                             "request_id": api.digest(request), "frozen": False,
                             "expected": {"raw": raw, "python": decoded}, **fields})

    invalid = {"ret": None, "err_code": 503, "err_msg": "Argument should not be null"}
    add("steps", "null-id", [GENERATE, 4, None, "$password"], invalid)
    add("steps", "null-password", [GENERATE, 4, repo("handoff", 4), None], invalid)
    for group, generate, create, reads in (("fresh", "c_setup", "c_setup", ("c_setup", *PHASES[:2])),
                                           ("handoff", "steps", PHASES[2], PHASES[2:])):
        for version in range(1 if group == "handoff" else 2, 5):
            rid = repo(group, version)
            prefix = f"{group}-v{version}"
            fields = {"version": version, "repo": rid}
            for n in range(2 if group == "handoff" else 1):
                add(generate, f"{prefix}-generate-{n}", [GENERATE, version, rid, "$password"],
                    generate=True, **fields)
            if version == 1:
                # 原版建库只支持 v2 至 v4。v1 走冻结库，另在探针内独立解封两份生成结果。
                continue
            add(create, prefix + "-create", [CREATE, rid, prefix, "", "$owner", "$magic", "$random-key",
                                             "$salt", version, None, None, None], rid, **fields)
            for phase in reads:
                add(phase, prefix + "-cold", [GET, rid, "$owner"],
                    {"ret": None, "err_code": 500, "err_msg": "Password was not set"})
                add(phase, prefix + "-check", ["seafile_check_passwd", rid, "$magic"], **fields)
                add(phase, prefix + "-set", [SET, rid, "$owner", "$password"])
                add(phase, prefix + "-get", [GET, rid, "$owner"],
                    {"ret": {"key": {"length": 64}, "iv": {"length": 32}}}, derived=True, **fields)
    return SimpleNamespace(steps=steps, symbols=symbols)


def restore(api, tmp, backend, sql_dir):
    base, root = tmp / "v2", tmp / "v5"
    base.mkdir()
    root.mkdir()
    data.restore_files(base, "granted")
    archive = HERE.parent / "fixtures/v5/encryption-data.tar.gz"
    require(api.file_sha256(archive) == ARCHIVE, "冻结加密库摘要不符")
    with tarfile.open(archive) as bundle:
        bundle.extractall(root, filter="data")
    (root / "data").rename(root / "seafile-data")
    shutil.copytree(base / "ccnet", root / "ccnet")
    info = {"v2_manifest": data.MANIFEST, "v5": [REQUESTS, EXPECTED, ARCHIVE]}
    if backend == "sqlite":
        return root, None, info
    initial = tmp / "initial"
    shutil.copytree(root / "seafile-data/storage", initial / "seafile-data/storage")
    statements, counts = data.mysql_data(root)
    with api.MySQLSandbox() as db:
        installed = db.initialize(sql_dir or fx.mysql_scripts(api, tmp))
        db.query(statements)
        info.update(mysql_version=installed["version"], mysql_image=installed["image_id"],
                    sql_sha256=installed["sql_sha256"], counts=counts)
        return initial, db.snapshot(), info


def mysql_start(api, db, snapshot, info):
    db.restore(snapshot)
    require(api.docker("inspect", "--format", "{{.Image}}", db.container_id) == info["mysql_image"], "MySQL 镜像变化")
    return db.query("SELECT @@server_uuid")


def probe(api, server, phase, spec, tmp, directory):
    load = {"c_setup": [], "steps": ["fresh"], "after_restart": ["fresh"],
            "after_c_handoff": ["handoff"], "verify": ["handoff"]}[phase]
    save = {"c_setup": "fresh", "steps": "handoff"}.get(phase)
    endpoint = f"{server.container_id}:/tmp/"
    for group in load:
        api.docker("cp", directory / (group + ".json"), endpoint + group + ".json")
    payload = {k: server.evidence[k] for k in ("pid", "binary", "sha256", "config")}
    batch = spec.steps[phase]
    result = server.run(HERE / "library_keys_probe.py", {
        **payload, "client_sha256": fx.CLIENT_SHA256, "batch": batch, "password": spec.symbols["password"],
        "load": load, "save": save, "export": [repo(save, v) for v in (2, 3, 4)] if save else [],
    })
    if save:
        api.docker("cp", endpoint + save + ".json", tmp / (save + ".json"))
    require(len(result) == len(batch), "调用次数不符")
    for case, item in zip(result, batch):
        require((case["name"], case["method"], case["frozen"], case["request"]) ==
                (item["name"], item["request"][0], item["frozen"], item["request_id"]), "请求身份不符")
        case["phase"] = phase
    return result


def state(api, root, db):
    storage = root / "seafile-data/storage"
    files = {p.relative_to(storage).as_posix(): api.file_sha256(p) for p in storage.rglob("*") if p.is_file()}
    return (*fx.sql.stopped(api, root, db), files)


def created(root, before, after, group):
    rows, other, counters, files = after
    require(other == before[1], "新建加密库更改了其他表或模式")
    repos = {repo(group, v): v for v in (2, 3, 4)}
    for table, values in rows.items():
        added = [r for r in values if r[1] in repos]
        require([r for r in values if r[1] not in repos] == before[0][table]
                and len(added) == (3 if table in WRITES else 0), f"建库变更的 {table} 行不符")
        if counters:
            require(counters[table] == before[2][table] + len(added), f"{table} 自增计数不符")
    added = set()
    for rid, version in repos.items():
        for table in WRITES:
            fx.target(rows, table, rid)
        head = fx.target(rows, "Branch", rid)[3]
        commit = fx.commit(root, rid, head)
        require(commit["enc_version"] == version and commit["encrypted"] == "true"
                and commit["parent_id"] is None and commit["root_id"] == "0" * 40, "加密初始提交不符")
        added.add(f"commits/{rid}/{head[:2]}/{head[2:]}")
    require(files.keys() - before[3].keys() == added and before[3].items() <= files.items(), "建库对象变更不符")


def prepare(api, backend, tmp, spec, programs, sql_dir):
    initial, snapshot, info = restore(api, tmp, backend, sql_dir)
    root = tmp / "seed"
    root.mkdir()
    with cc.sandbox(api, snapshot) as db:
        if db:
            info["mysql_uuid"] = mysql_start(api, db, snapshot, info)
        with api.CServer(initial, db) as server:
            info["process"] = fx.identify(api, server, db, programs, True)
            info["cases"] = probe(api, server, "c_setup", spec, tmp, tmp)
            server.stop_and_export(root)
        source = state(api, root, db)
        info.update(storage=api.storage_manifest(root), database_sha256=api.digest(source[:3]))
        return SimpleNamespace(root=root, snapshot=db.snapshot() if db else None, info=info, state=source)


def run_copy(api, seed, programs, spec, factory):
    with TemporaryDirectory(prefix="library-keys-copy-") as temp, cc.sandbox(api, seed.snapshot) as db:
        tmp = Path(temp)
        current = tmp / "input"
        shutil.copytree(seed.root, current)
        report = {"cases": [], "processes": [], "phases": {}}
        if db:
            report["mysql_uuid"] = mysql_start(api, db, seed.snapshot, seed.info)
            require(report["mysql_uuid"] != seed.info["mysql_uuid"], "复用造数 MySQL")
        before = state(api, current, db)
        require(before == seed.state, "未还原相同的造数副本")
        report["input_sha256"] = api.digest(before)
        for phase in PHASES:
            original = factory is None or phase in PHASES[2:]
            make = api.CServer if original else factory
            after = tmp / phase
            after.mkdir()
            with make(current, db) as server:
                report["processes"].append(fx.identify(api, server, db, programs, original))
                directory = seed.root.parent if phase in PHASES[:2] else tmp
                report["cases"].extend(probe(api, server, phase, spec, tmp, directory))
                server.stop_and_export(after)
            actual = state(api, after, db)
            if phase == "after_c_handoff":
                created(after, before, actual, "handoff")
            else:
                require(before == actual, f"{phase} 改变了数据库或对象")
            report["phases"][phase] = {"database_sha256": api.digest(actual[:3]),
                                       "storage": api.storage_manifest(after)}
            current, before = after, actual
        return report


def compare(api, backend, seed, spec, copies):
    expected = [(phase, item["name"], item["request_id"]) for phase in PHASES for item in spec.steps[phase]]
    for copy in copies:
        require(tuple(copy["phases"]) == PHASES and len(copy["processes"]) == 4, "重启或交接阶段缺失")
        require([(c["phase"], c["name"], c["request"]) for c in copy["cases"]] == expected, "步骤不完整")
    return cc.compare(api, copies, {"backend": backend, "container": seed.info["process"]["container"]})


def run(replay, backend, candidate=None, *, sql_dir=None):
    require(replay.REVISION == share.REVISION and backend in ("sqlite", "mysql"), "C 基线或后端不符")
    spec, programs = plan(replay), {}
    with TemporaryDirectory(prefix="library-keys-source-") as tmp:
        seed = prepare(replay, backend, Path(tmp), spec, programs, sql_dir)
        copies = [run_copy(replay, seed, programs, spec, None) for _ in range(2)]
        digest = compare(replay, backend, seed, spec, copies)
        if candidate is not None:
            copies.append(run_copy(replay, seed, programs, spec, candidate))
            compare(replay, backend, seed, spec, copies)
        cases = copies[0]["cases"]
        programs["config_sha256"] = replay.digest(programs.pop("config"))
        return {"backend": backend, "candidate_checked": candidate is not None, "c_revision": replay.REVISION,
                "client": share.CLIENT, "client_sha256": fx.CLIENT_SHA256, "programs": programs,
                "source": seed.info, "calls": len(cases), "cases": cases, "sha256": digest,
                "errors": sum(c["error"] is not None for c in cases),
                "instances": [{k: v for k, v in copy.items() if k != "cases"} for copy in copies]}
