"""Exercise virtual base commit maintenance and GC against SQLite."""

from contextlib import closing, contextmanager
from hashlib import sha256
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory

from check_fileserver_sync_client import await_condition, expect, head
from compare_fileserver import FIXTURE_JWT_KEY, configure, reserve_port, running_fileserver
from compare_permissions import call_raw, load_scenarios, prepare
from compare_share_writes import check, open_readonly, server


OWNER = "task29-owner@example.test"
ZERO = "0" * 40
MISSING_BASE = "a" * 40
UNKNOWN_REPO = "00000000-0000-4000-a000-000000000099"
VIEW_PATH = "/project"


@contextmanager
def stack(root, port, core, *, fileserver=None, go=False):
    configure(root, port, go=go, overrides={})
    env = {
        "ENABLE_GO_FILESERVER": str(go).lower(),
        "ENABLE_NOTIFICATION_SERVER": "false",
        "JWT_PRIVATE_KEY": FIXTURE_JWT_KEY.decode("ascii"),
    }
    flags = ("--enable-management-rpcs", "--enable-share-writes") if go else ()
    with server(core, root, env_overrides=env, extra_args=flags,
                require_running=True) as (rpc, endpoint):
        if fileserver is None:
            yield rpc, None
        else:
            with running_fileserver(fileserver, root, endpoint.parent, port, {**os.environ, **env},
                                    require_running=True) as process:
                yield rpc, process


def rows(root, query, parameters=()):
    with closing(open_readonly(root)) as db:
        return db.execute(query, parameters).fetchall()


def view_state(root, view):
    return rows(root, "SELECT origin_repo, path, base_commit FROM VirtualRepo WHERE repo_id = ?", (view,))


def queued(root):
    return rows(root, "SELECT repo_id, head_id FROM GoFileWriteQueue ORDER BY repo_id")


def contract(rpc, root, origin, view, base):
    invalid = {"ret": -1, "err_code": 503, "err_msg": "Invalid arguments"}
    no_view = {"ret": -1, "err_code": 503, "err_msg": "Virtual repo not found"}
    success = {"ret": 0}
    cases = (
        ("missing_commit", view, MISSING_BASE, success),
        ("zero_commit", view, ZERO, success),
        ("repeat_zero_commit", view, ZERO, success),
        ("invalid_repo_id", "bad-repo-id", ZERO, invalid),
        ("short_commit_id", view, "abcdef", invalid),
        ("uppercase_commit_id", view, "A" * 40, invalid),
        ("ordinary_repo", origin, ZERO, no_view),
        ("unknown_repo", UNKNOWN_REPO, ZERO, no_view),
        ("restore_real_commit", view, base, success),
    )
    results = {}
    current = base
    original_heads = (head(root, origin), head(root, view))
    for label, target, commit, expected in cases:
        response = call_raw(rpc, ["set_base_commit", target, commit])
        check(f"虚拟库 base commit RPC {label}", expected, response)
        if response == success:
            current = commit
        check(f"虚拟库映射 {label}", [(origin, VIEW_PATH, current)], view_state(root, view))
        check(f"写入仅改变 base commit {label}", original_heads, (head(root, origin), head(root, view)))
        results[label] = response
    return results


def import_file(rpc, origin, source):
    check(f"导入 {source.name}", 0, expect(rpc, "seafile_post_file", origin, str(source), VIEW_PATH,
                                         source.name, OWNER))
    file_id = expect(rpc, "seafile_get_file_id_by_path", origin, f"{VIEW_PATH}/{source.name}")
    blocks = expect(rpc, "seafile_list_file_blocks", origin, file_id, 0, 100).splitlines()
    check(f"{source.name} 有块引用", True, bool(blocks))
    return file_id, blocks


def delete_file(rpc, repo, directory, name):
    check(f"删除 {name}", 0, expect(rpc, "seafile_del_file", repo, directory, json.dumps([name]), OWNER))


def check_base_commit(args, install_dir):
    fixtures = args.fixtures.resolve(strict=True).parent / "v2"
    snapshot, _ = load_scenarios(fixtures, "permissions")
    port = reserve_port(set())
    binaries = install_dir / "seafile/bin"
    go_core = binaries / "seaf-server-go"
    go_fileserver = binaries / "fileserver"

    with TemporaryDirectory(prefix="sf-base29-", dir="/tmp") as directory:
        workspace = Path(directory)
        root = workspace / "instance"
        prepare(fixtures, snapshot, root)
        retained = workspace / "retained.txt"
        retained.write_bytes(b"task 29 retained virtual base content\n")
        orphan = workspace / "orphan.txt"
        orphan.write_bytes(b"task 29 collectable control block\n")

        with stack(root, port, args.baseline) as (rpc, _):
            check("建立 base commit 用例用户", 0,
                  expect(rpc, "add_emailuser", OWNER, "fixture-only-passphrase", 0, 1))
            origin = expect(rpc, "seafile_create_repo", "task 29 origin", "", OWNER, None, 2, None, None)
            check("建立原库目录", 0, expect(rpc, "seafile_mkdir_with_parents", origin, "/", "project", OWNER))
            _, orphan_blocks = import_file(rpc, origin, orphan)
            delete_file(rpc, origin, VIEW_PATH, orphan.name)
            file_id, retained_blocks = import_file(rpc, origin, retained)
            view = expect(rpc, "create_virtual_repo", origin, VIEW_PATH, "task 29 view", "", OWNER, "")
            base, old_view_head = head(root, origin), head(root, view)
            for repo in (origin, view):
                check("将 GC 历史保留限制在 head", 0, expect(rpc, "set_repo_history_limit", repo, 0))
            baseline = contract(rpc, root, origin, view, base)

        with stack(root, port, go_core, go=True) as (rpc, _):
            check("C/Go 私有 RPC 对拍", baseline, contract(rpc, root, origin, view, base))
            check("全零 base commit 暂挂合并", 0, expect(rpc, "set_base_commit", view, ZERO))
        with stack(root, port, go_core, go=True, fileserver=go_fileserver) as (rpc, _):
            check("重启后全零 base commit", [(origin, VIEW_PATH, ZERO)], view_state(root, view))
            check("重启后两边 head", (base, old_view_head), (head(root, origin), head(root, view)))
            delete_file(rpc, origin, VIEW_PATH, retained.name)
            origin_head = head(root, origin)
            check("暂停期间原库删除仍发布", True, origin_head != base)
            check("原库删除等待虚拟库合并", [(origin, origin_head)], queued(root))
            check("暂停期间视图保留文件", file_id,
                  expect(rpc, "seafile_get_file_id_by_path", view, f"/{retained.name}"))
            delete_file(rpc, view, "/", retained.name)
            view_head = head(root, view)
            check("暂停期间虚拟库删除仍发布", True, view_head != old_view_head)
            pending = sorted([(origin, origin_head), (view, view_head)])
            check("两项写入等待合并", pending, queued(root))
            check("虚拟库 head 已删除文件", None,
                  call_raw(rpc, ["seafile_get_file_id_by_path", view, f"/{retained.name}"]).get("ret"))

        # Start only the core while restoring the base so GC sees the unmerged revision.
        with stack(root, port, go_core, go=True) as (rpc, _):
            check("重启后仍暂停合并", [(origin, VIEW_PATH, ZERO)], view_state(root, view))
            check("重启后未合并的 head", (origin_head, view_head), (head(root, origin), head(root, view)))
            check("重启后仍有两项待发布工作", pending, queued(root))
            check("恢复实际 base commit", 0, expect(rpc, "set_base_commit", view, base))

        subprocess.run([str(binaries / "seafserv-gc"), "-F", str(root), "-c", str(root / "ccnet"),
                        "-d", str(root / "data"), "--rm-fs", origin], check=True, timeout=45,
                       env={**os.environ, "TZ": "UTC"})
        with stack(root, port, go_core, go=True) as (rpc, _):
            check("GC 后保留只有 base commit 引用的数据块", [],
                  json.loads(expect(rpc, "seafile_check_repo_blocks_missing", origin,
                                    json.dumps(retained_blocks))))
            check("GC 实际回收无引用的对照块", orphan_blocks,
                  json.loads(expect(rpc, "seafile_check_repo_blocks_missing", origin,
                                    json.dumps(orphan_blocks))))
            block_store = root / "data/storage/blocks" / origin
            recovered = b"".join((block_store / block[:2] / block[2:]).read_bytes() for block in retained_blocks)
            digest = sha256(recovered).hexdigest()
            check("GC 后可读取原始文件内容", sha256(retained.read_bytes()).hexdigest(), digest)

        with stack(root, port, go_core, go=True, fileserver=go_fileserver) as (rpc, process):
            await_condition(lambda: not queued(root), process)
            check("恢复后虚拟库 base 推进到原库 head",
                  [(origin, VIEW_PATH, head(root, origin))], view_state(root, view))
            check("恢复后虚拟库保持删除后的投影", None,
                  call_raw(rpc, ["seafile_get_file_id_by_path", view, f"/{retained.name}"]).get("ret"))
        with stack(root, port, args.baseline) as (rpc, _):
            check("锁定 C 接管后继续写入", 0,
                  expect(rpc, "seafile_post_empty_file", origin, VIEW_PATH, "handoff.txt", OWNER))
            check("C 写入可从原库读取", ZERO,
                  expect(rpc, "seafile_get_file_id_by_path", origin, f"{VIEW_PATH}/handoff.txt"))

    return {
        "compared_rpc_cases": len(baseline),
        "rpc_responses": baseline,
        "queued_jobs_after_restart": len(pending),
        "retained_blocks": len(retained_blocks),
        "retained_content_sha256": digest,
        "collected_control_blocks": len(orphan_blocks),
        "resumed_projection": True,
        "c_handoff_write": True,
    }
