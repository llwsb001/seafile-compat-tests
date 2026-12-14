"""为权限、分享和配额场景恢复受摘要保护的 v2 合成数据。"""

from collections import Counter
from contextlib import closing
import hashlib
import json
from pathlib import Path
import re
import shutil
import sqlite3
import tarfile
from tempfile import TemporaryDirectory
from uuid import UUID

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent / "fixtures/v2"
MANIFEST = "8a5769220d1b740730d398fd6a42d1a9f2bed8b31b32fc1a317663b13ed866d4"
PATHS = {
    "seafile.db": "seafile-data/seafile.db", "config.db": "ccnet/misc/config.db",
    "groupmgr.db": "ccnet/GroupMgr/groupmgr.db", "orgmgr.db": "ccnet/OrgMgr/orgmgr.db",
    "usermgr.db": "ccnet/PeerMgr/usermgr.db",
}
TABLES = {
    "seafile.db": ("Branch", "Repo", "RepoOwner", "RepoGroup", "InnerPubRepo", "RepoHead",
                   "RepoSize", "VirtualRepo", "RepoFileCount", "RepoInfo", "SharedRepo", "SystemInfo"),
    "groupmgr.db": ("Group", "GroupUser", "GroupStructure"),
    "orgmgr.db": ("Organization", "OrgUser"),
    "usermgr.db": ("EmailUser",),
}


def require(valid, message):
    if not valid:
        raise ValueError(message)


def checked(name):
    manifest = (ROOT / "manifest.json").read_bytes()
    require(hashlib.sha256(manifest).hexdigest() == MANIFEST, "v2 清单不符")
    expected = json.loads(manifest)["sha256"][name]
    path = ROOT / name
    require(hashlib.sha256(path.read_bytes()).hexdigest() == expected, f"{name} 摘要不符")
    return path


def restore_files(root, snapshot):
    require(snapshot in ("granted", "revoked") and not any(root.iterdir()), "需要空目录和有效快照")
    sources = {name: checked(f"db/{snapshot}/{name}") for name in PATHS}
    storage_path = checked("storage.tar.gz")
    for name, relative in PATHS.items():
        dest = root / relative
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(sources[name], dest)
    with tarfile.open(storage_path) as archive:
        archive.extractall(root / "seafile-data", filter="data")


def sql_value(value):
    if value is None:
        return "NULL"
    if type(value) is int:
        return str(value)
    require(isinstance(value, str), "不支持的 v2 测试字段")
    return "_utf8mb4 X'" + value.encode().hex() + "'"


def mysql_data(root):
    """只移植冻结样本中的合成业务行，表结构完全取自锁定的 MySQL 安装脚本。"""
    statements, counts = [], {}
    for name, tables in TABLES.items():
        statements.append("USE seafile_db;" if name == "seafile.db" else "USE ccnet_db;")
        uri = (root / PATHS[name]).as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            for table in tables:
                cursor = conn.execute(f'SELECT * FROM "{table}" ORDER BY rowid')
                fields = [col[0] for col in cursor.description]
                require(all(re.fullmatch(r"[a-zA-Z0-9_]+", col) for col in fields), "非法列名")
                columns = ", ".join("`" + col + "`" for col in fields)
                rows = ["(" + ", ".join(map(sql_value, row)) + ")" for row in cursor]
                require(rows, f"{table} 缺少造数")
                counts[table] = len(rows)
                statements.append(f"INSERT INTO `{table}` ({columns}) VALUES " + ", ".join(rows) + ";")
    return "\n".join(statements), counts


def prepare(api, backend, initial, snapshot, sql_dir, *, record_uuid=False):
    require(backend in ("sqlite", "mysql"), "未知数据库后端")
    if backend == "sqlite":
        restore_files(initial, snapshot)
        return None, {"mysql_uuid": None} if record_uuid else {}
    require(sql_dir is not None, "缺少原版安装 SQL")
    with TemporaryDirectory(prefix="permission-import-") as tmp:
        stage = Path(tmp)
        restore_files(stage, snapshot)
        statements, counts = mysql_data(stage)
        (initial / "seafile-data").mkdir()
        shutil.copytree(stage / "seafile-data/storage", initial / "seafile-data/storage")
    with api.MySQLSandbox() as db:
        info = db.initialize(sql_dir)
        db.query(statements)
        checks = []
        for name, tables in TABLES.items():
            schema = "seafile_db" if name == "seafile.db" else "ccnet_db"
            checks.extend(f"SELECT COUNT(*) FROM {schema}.`{table}`" for table in tables)
        require(list(map(int, db.query(";".join(checks)).splitlines())) == list(counts.values()),
                "MySQL 业务行数与快照不同")
        source = {"mysql_version": info["version"], "sql_sha256": info["sql_sha256"],
                  "mysql_image": info["image_id"], "counts": counts}
        if record_uuid:
            identity = db.query("SELECT @@server_uuid")
            require(str(UUID(identity)) == identity, "MySQL 造数实例标识无效")
            source["mysql_uuid"] = identity
        return db.snapshot(), source


def storage(api, root):
    """v2 只有目录与提交，空目录使用全零对象 ID，不要求存在内容块。"""
    path = root / "seafile-data/storage"
    files = {p.relative_to(path).as_posix(): api.file_sha256(p) for p in path.rglob("*") if p.is_file()}
    counts = Counter(key.split("/", 1)[0] for key in files)
    require(counts["fs"] and counts["commits"], "对象目录不完整")
    return {"counts": dict(counts), "sha256": api.digest(files)}


def database(api, root, db):
    if db is not None:
        return hashlib.sha256(db.snapshot()).hexdigest()
    files = {p.relative_to(root).as_posix(): api.file_sha256(p) for p in root.rglob("*.db")}
    require(all(name in files for name in PATHS.values()), "缺少 SQLite 业务库")
    return api.digest(files)
