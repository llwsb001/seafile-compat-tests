"""跨存储格式的负对照。构造数据只检验断言，真实服务由独立回放覆盖。"""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import runpy
from struct import pack
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

if __package__:
    from . import v0_transfer_fixture as f, read_rpc_matrix as rpc
else:
    import v0_transfer_fixture as f
    import read_rpc_matrix as rpc

m, v0 = f.model, f.v0
A, B, P, E = m.ACTIVE
CASES = {tx.name: tx for tx in f.WRITES["steps"]}
API = SimpleNamespace(REVISION=f.share.REVISION, digest=lambda value: rpc.sha(rpc.canonical(value)))
IDS = {name: f"00000000-0000-4000-8000-{i:012d}" for i, name in enumerate(m.ACTIVE)}


def state(*files):
    s = object.__new__(m.State)
    s.symbols = dict(IDS, owner="owner@example.test")
    s.expected = {a: {file["size"]: file for file in files} for a in m.ACTIVE}
    s.indexed = {a: [] for a in m.ACTIVE}
    s.entries = {a: {} for a in m.ACTIVE}
    s.trees, s.objects, s.unchecked, s.views = {v0.ZERO: {}}, {}, {}, {}
    return s


def binary_delta(alias, file, oid):
    rid = IDS[alias]
    raw = pack(">IQ", 1, file["size"]) + b"".join(bytes.fromhex(b["id"]) for b in file["blocks"])
    return {v0.path("fs", rid, oid): {"sha256": sha256(raw).hexdigest()},
            **{v0.path("blocks", rid, b["id"]): {"sha256": b["sha256"]} for b in file["blocks"]}}


class FormatTest(unittest.TestCase):
    def test_import_keeps_v1_id_but_rejects_json_reordered_blocks_and_wrong_store(self):
        file = m.m.plain_file(f.p.LARGE)
        size, oid, blocks = file["size"], file["id"], file["blocks"]
        self.assertEqual([b["size"] for b in blocks], [8 << 20, 19])
        self.assertNotEqual(oid, v0.file_id(blocks))
        good = binary_delta(A, file, oid)
        wrong = deepcopy(good)
        wrong[v0.path("fs", IDS[A], oid)]["sha256"] = sha256(zlib.compress(m.m.model.file_data(size, blocks))).hexdigest()
        for bad in (wrong, binary_delta(A, file, v0.file_id(blocks)), binary_delta(B, file, oid),
                    binary_delta(A, dict(file, blocks=blocks[::-1]), oid)):
            trial = state(file)
            trial.receive(bad)
            with self.assertRaises(ValueError):
                trial.legacy_file(A, size, oid)
        current = state(file)
        current.receive(good)
        self.assertEqual(current.legacy_file(A, size, oid), oid)
        self.assertFalse(current.unchecked)
        with self.assertRaisesRegex(ValueError, "旧对象"):
            current.receive(good)

    def test_zero_id_crossing_materializes_binary_or_json(self):
        file = m.m.plain_file(0)
        current = state(file)
        self.assertEqual(current.legacy_file(A, 0), v0.ZERO)
        self.assertFalse(current.objects)
        with self.assertRaisesRegex(ValueError, "fs"):
            current.legacy_file(A, 0, v0.ZERO)
        current.receive(binary_delta(A, file, v0.ZERO))
        self.assertEqual(current.legacy_file(A, 0, v0.ZERO), v0.ZERO)
        self.assertEqual(current.indexed[A], [file])
        entry = dict(id=v0.ZERO, size=0, name="empty", mtime=0, mode=v0.FILE)
        data = f.cross.EMPTY
        oid = m.v1.sha1(data)
        self.assertNotEqual(oid, v0.ZERO)
        current.receive({v0.path("fs", IDS[P], oid): {"fs": data.decode(), "sha256": sha256(zlib.compress(data)).hexdigest()}})
        self.assertEqual(current.copy_entry(CASES["export-tree"], entry, "empty"),
                         dict(entry, modifier=current.symbols["owner"], id=oid))
        self.assertFalse(current.unchecked)

    def test_decrypted_file_keeps_cipher_file_id_but_uses_clear_block(self):
        plain = m.m.plain_file(16)
        cipher = dict(plain, id="c" * 40, blocks=[dict(id="a" * 40, size=32, sha256="b" * 64)])
        source = dict(id=cipher["id"], mode=v0.FILE, size=16, mtime=99)
        current = state(plain)
        tx = CASES["decrypt-fresh"]
        with self.assertRaisesRegex(ValueError, "来源文件"):
            current.copy_entry(tx, source, "clear.bin")
        current.indexed[E].append(cipher)
        trial = deepcopy(current)
        trial.receive(binary_delta(B, cipher, cipher["id"]))
        with self.assertRaisesRegex(ValueError, "blocks"):
            trial.copy_entry(tx, source, "clear.bin")
        current.receive(binary_delta(B, plain, cipher["id"]))
        self.assertEqual(current.copy_entry(tx, source, "clear.bin"), dict(source, mtime=0, name="clear.bin"))
        self.assertEqual(current.indexed[B], [dict(plain, id=cipher["id"])])
        self.assertFalse(current.unchecked)

    def test_v0_statistics_are_distinct_from_tree_size(self):
        current = state()
        current.commits = {A: dict(repo_id=IDS[A], commit_id="a" * 40, root_id="b" * 40)}
        nested = {"中文.txt": dict(name="中文.txt", id="c" * 40, mode=v0.FILE, size=17)}
        oid, raw = v0.directory(nested)
        key = v0.path("fs", IDS[A], oid)
        current.receive({key: {"sha256": sha256(raw + b"x").hexdigest()}})
        with self.assertRaisesRegex(ValueError, "fs"):
            current.directory(A, nested)
        current.unchecked[key]["sha256"] = sha256(raw).hexdigest()
        current.entries[A]["tree"] = dict(name="tree", id=current.directory(A, nested), mode=v0.DIR)
        current.refresh(A)
        view = current.views[A]
        self.assertEqual((view["storage_version"], view["count"], view["size"], view["logical_size"]), (0, 1, 0, 17))

    def test_probe_must_retain_old_bytes_and_decode_only_v1(self):
        with patch.object(sys, "path", [str(f.HERE), *sys.path]):
            changes = runpy.run_path(str(f.HERE / "v0_transfer_probe.py"))["changes"]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            oid = "d" * 40
            old, new = [v0.path("fs", IDS[alias], oid) for alias in (A, P)]
            for name, raw in ((old, pack(">IQ", 1, 0)), (new, zlib.compress(f.cross.EMPTY))):
                path = root / name
                path.parent.mkdir(parents=True)
                path.write_bytes(raw)
            added = changes(root, {}, [IDS[A]])["added"]
            self.assertNotIn("fs", added[old])
            self.assertEqual(added[new]["fs"].encode(), f.cross.EMPTY)
            for previous in ({old: "0" * 64}, {"missing": "0" * 64}):
                with self.assertRaisesRegex(rpc.MatrixError, "旧对象"):
                    changes(root, previous, [IDS[A]])

    def test_reject_equivalent_json_in_different_physical_streams(self):
        with patch.object(sys, "path", [str(f.HERE), *sys.path]):
            changes = runpy.run_path(str(f.HERE / "v0_transfer_probe.py"))["changes"]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            # no-folder 预检后留下的是有块的文件对象，尽管从未发布目录，也必须逐字核对。
            item = m.m.plain_file(32)
            data = m.m.model.file_data(32, item["blocks"])
            path = root / v0.path("fs", IDS[P], item["id"])
            path.parent.mkdir(parents=True)
            standard = zlib.compress(data)
            path.write_bytes(standard)
            self.assertTrue(changes(root, {}, [])["added"])
            for bad in (zlib.compress(data, 0), standard + b"extra"):
                self.assertEqual(zlib.decompress(bad), data)
                path.write_bytes(bad)
                with self.subTest(size=len(bad)), self.assertRaisesRegex(rpc.MatrixError, "压缩字节"):
                    changes(root, {}, [])


class PlanTest(unittest.TestCase):
    def test_three_directions_copy_and_move_and_same_repo(self):
        self.assertEqual([len(f.WRITES[p]) for p in f.PHASES], [19, 0, 4, 0])
        for src, dst in ((P, A), (A, P), (A, B), (A, A)):
            self.assertEqual({t.move for t in f.HOT if (t.src, t.dst) == (src, dst) and not t.reason}, {True, False})
        self.assertEqual(CASES["local-move"].changed, (A,))
        self.assertEqual(CASES["legacy-wide"].changed, (B, A))
        self.assertEqual(CASES["local-collision"].renamed, ("native (1).bin",))
        self.assertEqual(CASES["export-overwrite"].item()["request"][-4], 1)
        self.assertEqual(CASES["quota-equality"].status()["raw"]["ret"]["failed-reason"], "Quota is full")
        self.assertEqual(m.QUOTA - m.USAGE, f.p.LARGE + 33)
        self.assertEqual(f.LENGTHS, (191, 94, 208, 102))

    def test_cancel_keeps_only_first_file_without_publication(self):
        tx = CASES["cancel-move"]
        self.assertEqual(tx.progress, (1, 2))
        first, guard = m.m.plain_file(15), m.m.plain_file(16)
        current = state(first, guard)
        current.indexed[P] = [first, guard]
        for name, file in zip(tx.sources, (first, guard), strict=True):
            current.entries[P][name] = dict(id=file["id"], mode=v0.FILE, size=file["size"], name=name, mtime=1)
        session = object.__new__(f.Session)
        session.state = current
        self.assertEqual(session.guard(tx), v0.path("fs", IDS[P], guard["id"]))
        before = deepcopy(current.entries)
        with self.assertRaisesRegex(ValueError, "blocks"):
            current.apply(tx, {}, [])
        current.receive(binary_delta(A, first, first["id"]))
        self.assertEqual(current.apply(tx, {}, []), [])
        self.assertFalse(current.unchecked)
        self.assertEqual(current.entries, before)
        self.assertEqual(current.indexed[A], [first])

    def test_missing_lease_reversed_deletion_and_restart_drift_fail(self):
        seed = SimpleNamespace(info={"database_sha256": "db", "storage": {}, "views": {}, "cases": [{}] * 37,
                                     "process": {"container": "seed"},
                                     "bootstrap": {"process": {"container": "first"}, "cases": [{}, {}]}})
        cases, phases = [], {}
        for phase, count in zip(f.PHASES, f.LENGTHS, strict=True):
            cases += [dict(phase=phase, name=f"{phase}-{i}") for i in range(count)]
            writes = [dict(name=t.name, task=t.status()["raw"]["ret"] if t.task else None,
                           lease_break=t.reason == "canceled", commits=[dict(alias=a) for a in t.changed])
                      for t in f.WRITES[phase]]
            phases[phase] = dict(before={}, views={}, files={}, writes=writes, storage={}, rows_sha256="db",
                                 other_sha256="other", counters_sha256="counters", fs_blocks_sha256="a" * 64)
        report = dict(phases=phases, cases=cases, input_sha256=API.digest(["db", {}]),
                      processes=[{"container": phase} for phase in f.PHASES])
        self.assertEqual(f.compare(API, "sqlite", seed, [report]), API.digest(cases))
        different = deepcopy(report)
        for process in different["processes"]:
            process["container"] += "-other"
        for row in different["phases"].values():
            row["fs_blocks_sha256"] = "b" * 64
        with self.assertRaisesRegex(ValueError, "物理摘要"):
            f.compare(API, "sqlite", seed, [report, different])
        for change in ("cancel", "reverse", "restart", "shared"):
            bad = deepcopy(report)
            writes = {w["name"]: w for w in bad["phases"]["steps"]["writes"]}
            if change == "cancel":
                writes["cancel-move"]["lease_break"] = False
            if change == "reverse":
                writes["legacy-wide"]["commits"].reverse()
            if change == "restart":
                bad["phases"]["verify"]["storage"] = {"unexpected": True}
            if change == "shared":
                bad["processes"][0]["container"] = "first"
            with self.subTest(change=change), self.assertRaises(ValueError):
                f.compare(API, "sqlite", seed, [bad])

    def test_failed_c_pair_prevents_candidate(self):
        with patch.object(f, "prepare", return_value=Mock()), patch.object(f, "run_copy") as run, \
                patch.object(f, "compare", side_effect=ValueError("自比不符")):
            with self.assertRaisesRegex(ValueError, "自比不符"):
                f.run(API, "mysql", Mock())
            self.assertEqual([call.args[-1] for call in run.call_args_list], [None, None])


if __name__ == "__main__":
    unittest.main()
