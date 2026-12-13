"""加密历史恢复的对象、负对照及交接门槛，不以构造结果充当服务端回放。"""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import runpy
import secrets
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

if __package__:
    from . import encrypted_paths_fixture as f, read_rpc_matrix as rpc
else:
    import encrypted_paths_fixture as f
    import read_rpc_matrix as rpc

m, plan, p, alias = f.model, f.plan, f.p, f.ALIAS
v1, paths, history = plan.v1, plan.paths, plan.history
API = SimpleNamespace(REVISION=f.share.REVISION, canonical=rpc.canonical,
                      digest=lambda obj: rpc.sha(rpc.canonical(obj)),
                      file_sha256=lambda path: sha256(path.read_bytes()).hexdigest())


def snapshot():
    with TemporaryDirectory() as tmp:
        root, _, _ = f.keys.restore(API, Path(tmp), "sqlite", None)
        state = f.v.model.State(API, root, None)
        rid = state.symbols[alias]
        # 构造一个独立的新头，保留原版冻结文件和全部真实加密字段。
        current = state.commits[alias]
        item = dict(state.entries[alias]["sealed.txt"], name="payload.txt", size=69)
        state.payload = {"payload.txt": item}
        sub = v1.fs_bytes({"dirents": [item], "type": 3, "version": 1})
        state.entries[alias]["team"] = {"id": v1.sha1(sub), "name": "team", "mtime": 10, "mode": 0o40000}
        top = v1.fs_bytes({"dirents": paths.ordered(state.entries[alias]), "type": 3, "version": 1})
        current.update(root_id=v1.sha1(top), ctime=10, parent_id=current["commit_id"])
        current["commit_id"] = v1.commit_id(json.dumps(current).encode())
        for data in (sub, top):
            name = m.model.path("fs", rid, v1.sha1(data))
            file = root / "seafile-data/storage" / name
            file.parent.mkdir(exist_ok=True)
            file.write_bytes(zlib.compress(data))
            state.files[name] = API.file_sha256(file)
        state.history = m.History(state, root)
    return state


def write(state, step, obj, delta=None):
    h = state.history
    rows = deepcopy(state.rows)
    m.target(rows, "Branch", h.repo)[3] = obj["commit_id"]
    key = m.model.path("commits", h.repo, obj["commit_id"])
    data = json.dumps(obj, ensure_ascii=False).encode()
    return h.apply(state, step, [11, 13], rows, {key: data.hex(), **(delta or {})})


def restore_input():
    state = snapshot()
    h = state.history
    old = state.commits[alias]
    h.change_password(dict(old, key=secrets.token_hex(48), pwd_hash=secrets.token_hex(32)), 11)
    changed = h.commits[-1]
    desc = "Reverted repo to status at 1970-01-01 00:00:10."
    commit = dict(changed, parent_id=h.head, description=desc, ctime=12)
    commit["commit_id"] = v1.commit_id(json.dumps(commit).encode())
    return state, next(step for step in plan.changed() if step.name == "repo"), commit


class HistoryChecks(unittest.TestCase):
    def test_plan_separates_source_and_view(self):
        self.assertEqual([s["request"][0] for s in plan.setup()],
                         [paths.DIR, paths.DIR, p.SET, p.GET, p.POST, "create_virtual_repo"])
        self.assertNotEqual(f.v.spec.VIEWS[f.VIEW], alias)
        locked = {step.name: step for step in plan.locked()}
        self.assertEqual(locked["rename-conflict"].error, paths.EXISTS)
        self.assertTrue(locked["batch"].scheduled)
        self.assertFalse(locked["rename-file"].scheduled)
        self.assertFalse(locked["parents-existing"].publishes)
        self.assertEqual([s.method for s in plan.changed() if s.publishes],
                         [history.FILE, history.DIR, history.REPO])
        self.assertEqual([s.expected() for s in plan.changed() if s.name in ("dir-as-file", "file-as-dir")],
                         [{"ret": -1}] * 2)

    def test_repo_restores_old_tree_with_current_wrapping_and_parent(self):
        state, step, obj = restore_input()
        h = state.history
        parent = h.head
        old = h.versions["old"][0]
        write_info = write(state, step, obj)
        self.assertEqual((write_info["parent"], write_info["root"]), (parent, old["root_id"]))
        self.assertEqual((write_info["size"], write_info["file_count"]), (125, 2))
        self.assertEqual(m.target(state.rows, "RepoSize", h.repo)[2:], [125, obj["commit_id"]])
        for key in ("key", "pwd_hash"):
            self.assertNotEqual(old[key], state.commits[alias][key])
            self.assertNotIn(obj[key], rpc.canonical(write_info))

    def test_parent_and_envelope_are_checked_even_when_commit_id_is_unchanged(self):
        state, step, obj = restore_input()
        old = state.history.versions["old"][0]
        for key, value in (("parent_id", old["commit_id"]), ("salt", secrets.token_hex(32)),
                           ("key", old["key"]), ("pwd_hash", old["pwd_hash"]),
                           ("pwd_hash_params", "1,1024,2"), ("enc_version", 3)):
            wrong = dict(obj, **{key: value})
            self.assertEqual(v1.commit_id(json.dumps(wrong).encode()), obj["commit_id"])
            with self.subTest(field=key), self.assertRaisesRegex(ValueError, "加密字段"):
                write(deepcopy(state), step, wrong)

    def test_no_new_block_or_orphan_allowed_on_restore_or_rejection(self):
        state, step, obj = restore_input()
        block = m.model.path("blocks", state.history.repo, "a" * 40)
        with self.assertRaisesRegex(ValueError, "增量对象"):
            write(deepcopy(state), step, obj, {block: "ff"})
        failed = next(s for s in plan.locked() if s.name == "bad-delete")
        with self.assertRaisesRegex(ValueError, "增量对象"):
            state.history.apply(state, failed, [10, 11], state.rows, {block: "ff"})

    def test_ciphertext_replacement_and_corrupt_fs_are_rejected(self):
        state = snapshot()
        block = next(k for k in state.files if k.startswith("blocks/"))
        with self.assertRaisesRegex(ValueError, "被覆盖"):
            state.receive({block: "ff"})
        data = zlib.compress(b"{}")
        for invalid in (data[:-1], data + b"x"):
            with self.assertRaisesRegex(ValueError, "压缩流"):
                m.unpack(invalid.hex())

    def test_wrong_encryption_material_or_actual_block_fails_readback(self):
        lib, virt, crypto = Mock(), Mock(), Mock()
        with patch.dict(sys.modules, read_rpc_matrix=rpc, encrypted_library_probe=lib,
                        encrypted_virtual_probe=virt, library_keys_probe=crypto):
            verify = runpy.run_path(str(f.HERE / "encrypted_paths_probe.py"))["verify"]
        obj = {"key": "55" * 48, "salt": "11" * 32}
        material = {"key": "33" * 32, "iv": "22" * 16}
        item = {"material": material, "commit": obj, "password": secrets.token_hex(16)}
        spec = {"libraries": [item], "payload_sha256": "ok", "block": {}}
        crypto.derive.return_value = (bytes.fromhex(material["key"]), bytes.fromhex(material["iv"]))
        crypto.decrypt.return_value = bytes(32)
        lib.verify_block.return_value = "ok"
        self.assertTrue(verify(spec))
        crypto.keys.assert_called_once_with(item, material, {}, item["password"])
        lib.verify_block.return_value = "other"
        self.assertFalse(verify(spec))
        for field in ("key", "iv"):
            with patch.dict(material, {field: "aa" * 16}), self.assertRaises(rpc.MatrixError):
                verify(spec)
        virt.verify_view.return_value = False
        with self.assertRaises(rpc.MatrixError):
            verify(spec)


class HandoffChecks(unittest.TestCase):
    def test_candidate_waits_for_both_references_to_match(self):
        seed = SimpleNamespace(state=snapshot(), info={})
        with patch.object(f.v, "prepare", return_value=seed), patch.object(f, "run_copy") as run, \
                patch.object(f, "compare", side_effect=ValueError("different")):
            with self.assertRaisesRegex(ValueError, "different"):
                f.run(API, "sqlite", Mock())
        self.assertEqual([c.args[-1] for c in run.call_args_list], [None, None])

    def test_wrong_backend_revision_or_sample_stops_before_start(self):
        with patch.object(f.v, "prepare") as prepare:
            for overrides in ({"REVISION": "bad"}, {"file_sha256": lambda _: "wrong"}):
                with self.assertRaises(ValueError):
                    f.run(SimpleNamespace(**{**vars(API), **overrides}), "mysql")
            with self.assertRaises(ValueError):
                f.run(API, "other")
            prepare.assert_not_called()

    def test_phase_programs_may_not_be_swapped_or_reused(self):
        seed = SimpleNamespace(info={"process": {"sha256": "c", "container": "seed"}})
        labels = ["mkdir", "parents", "empty", "nested-empty", "rename-file", "rename-dir", "batch",
                  "delete-team", "locked-file", "view-empty-write", "writeback", "delete-files", "replacement",
                  "change", "file", "directory", "repo"]
        copies = []
        for n in range(3):
            procs = [{"container": f"{n}-{i}", "sha256": "r" if i < 2 and n == 2 else "c"} for i in range(4)]
            phases = {}
            for phase, names in zip(f.PHASES, (labels, [], ["continued"], []), strict=True):
                writes = [{"label": name, "alias": f.VIEW if name == "view-empty-write" else alias,
                           "event_ctime": None if name == "view-empty-write" else 1} for name in names]
                fields = ("origins", "views", "rows_sha256", "other_sha256", "counters_sha256", "storage")
                phases[phase] = dict.fromkeys(fields, "unchanged")
                phases[phase].update(writes=writes, decrypted=list(f.ALIASES))
            copies.append(dict(phases=phases, processes=procs, cases=[{"name": "read"}],
                               input_sha256="initial", mysql_uuid=f"server-{n}"))
        f.compare(API, "mysql", seed, copies)
        for key, change in (("sha256", "r"), ("container", "seed")):
            with patch.dict(copies[2]["processes"][2], {key: change}), self.assertRaises(ValueError):
                f.compare(API, "mysql", seed, copies)
        for key, change in (("storage", "other"), ("decrypted", []), ("writes", [])):
            with patch.dict(copies[2]["phases"]["steps"], {key: change}), self.assertRaises(ValueError):
                f.compare(API, "mysql", seed, copies)
        for key in ("input_sha256", "mysql_uuid"):
            with patch.dict(copies[2], {key: "other" if key == "input_sha256" else "server-1"}), \
                    self.assertRaises(ValueError):
                f.compare(API, "mysql", seed, copies)
