"""冻结加密库的路径与恢复请求，以及每次写入的确定性预期。"""

from pathlib import Path
import runpy
from types import SimpleNamespace

HERE = Path(__file__).resolve().parent
history = SimpleNamespace(**runpy.run_path(str(HERE / "history_restore_fixture.py")))
virtual = SimpleNamespace(**runpy.run_path(str(HERE / "encrypted_virtual_fixture.py")))
changes, paths, v1 = history.changes, history.paths, history.v1
p, spec = virtual.p, virtual.spec
Step, Change, Restore = paths.Step, changes.Change, history.Restore
ALIAS, ORIGIN, VIEW = "v4-argon2id", "v4", "magic4"


def setup():
    # 用不同来源隔离整库回滚与虚拟库合并。只有前者预先写入 69 字节加密文件。
    return [
        p.step("prepare-" + alias, [paths.DIR, "$" + alias, "/", "team", p.OWNER], write=alias)
        for alias in (ORIGIN, ALIAS)
    ] + [
        *p.unlock("source", ALIAS, "$password"),
        p.step("seed-payload", spec.post(ALIAS, "/team", "payload.txt"), write=ALIAS),
        p.step("magic4-create", spec.create(ORIGIN, "$password"), "$magic4", capture=VIEW),
    ]


def locked():
    yield Step("mkdir", paths.DIR, "/", "scratch", "/scratch")
    yield Step("mkdir-conflict", paths.DIR, "/", "sealed.txt", error=paths.EXISTS)
    yield Step("parents", paths.PARENTS, "/", "pack/inbox", "/pack/inbox")
    yield Step("parents-existing", paths.PARENTS, "/", "pack/inbox")
    yield Step("parents-absolute", paths.PARENTS, "/", "/lost", error=(503, "Invalid relative path"))
    yield Step("empty", paths.EMPTY, "/pack/inbox", "空.txt", "/pack/inbox/空.txt")
    yield Step("empty-existing", paths.EMPTY, "/pack/inbox", "空.txt", error=paths.EXISTS)
    yield Step("empty-missing", paths.EMPTY, "/gone", "lost", error=paths.FAILED)
    yield Step("nested-empty", paths.EMPTY, "/scratch", "dust", "/scratch/dust")
    yield Change("rename-conflict", changes.RENAME, ("/", "sealed.txt", "scratch"), error=paths.EXISTS)
    yield Change("rename-file", changes.RENAME, ("/", "sealed.txt", "draft.dat"),
                 'Renamed "sealed.txt"', ("/sealed.txt",), "draft.dat")
    yield Change("rename-dir", changes.RENAME, ("/", "scratch", "trash"),
                 'Renamed directory "scratch"', ("/scratch",), "trash")
    yield Change("bad-delete", changes.DELETE, ("/", "["), error=changes.BAD_LIST)
    yield Change("batch", changes.BATCH, ('["/pack/inbox/空.txt","/trash/dust"]',),
                 'Deleted "空.txt" and 1 more files', ("/pack/inbox/空.txt", "/trash/dust"))
    yield Change("delete-team", changes.DELETE, ("/", '["team"]'), 'Removed directory "team"', ("/team",))
    yield Change("delete-absent", changes.DELETE, ("/", '["team"]'))
    yield Restore("locked-file", history.FILE, "old", "/sealed.txt", output="/sealed.txt")


def unlocked():
    yield Change("delete-files", changes.DELETE, ("/", '["draft.dat","sealed.txt"]'),
                 'Deleted "sealed.txt" and 1 more files', ("/sealed.txt", "/draft.dat"))
    yield Step("replacement", paths.EMPTY, "/", "sealed.txt", "/sealed.txt")


def changed():
    yield Restore("repo-missing", history.REPO, "1" * 40, error=(500, "Commit doesn't exist"))
    yield Restore("dir-as-file", history.FILE, "old", "/team", result=-1)
    yield Restore("file-as-dir", history.DIR, "old", "/sealed.txt", result=-1)
    yield Restore("missing-path", history.FILE, "old", "/absent", error=(503, "failed to get dirent"))
    yield Restore("file", history.FILE, "old", "/sealed.txt", output="/sealed.txt")
    yield Restore("directory", history.DIR, "old", "/team", output="/team")
    yield Restore("repo", history.REPO, "old", output="/")


def inspect(phase):
    items = [
        p.step("sealed", [history.first.LOOKUP, "$" + ALIAS, "/sealed.txt"], "$sealed"),
        p.step("payload", [history.first.LOOKUP, "$" + ALIAS, "/team/payload.txt"], "$file"),
        p.step("block", ["seafile_list_file_blocks", "$" + ALIAS, "$file", 0, -1], "$blocks"),
        p.step("renamed-gone", [history.first.LOOKUP, "$" + ALIAS, "/draft.dat"], None),
        p.step("pack-gone", ["seafile_get_dir_id_by_path", "$" + ALIAS, "/pack"], None),
        p.step("view-empty", [history.first.LOOKUP, "$" + VIEW, "/pending"], v1.ZERO),
        p.step("merged-empty", [history.first.LOOKUP, "$" + ORIGIN, "/team/pending"], v1.ZERO),
        p.step("size", ["seafile_server_repo_size", "$" + ALIAS], 194 if phase == "verify" else 125),
        p.step("takeover-path", [history.first.LOOKUP, "$" + ALIAS, "/continued.txt"],
               "$file" if phase == "verify" else None),
        p.step("no-other-event", p.POP, None),
    ]
    return items
