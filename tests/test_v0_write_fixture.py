"""v0 空库引导、原版对象向量和写入回放的负对照。单测不启动服务。"""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import read_rpc_matrix as rpc, v0_write_fixture as f
else:
    import read_rpc_matrix as rpc
    import v0_write_fixture as f

m, p, v0 = f.model, f.p, f.v0
API = SimpleNamespace(REVISION=f.files.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: sha256(path.read_bytes()).hexdigest())
RID = "3d7bf37c-6c37-48ea-bae6-5cc4e73f2c56"
STEPS = {step.label: step for step in p.STEPS}
with patch.dict(sys.modules, read_rpc_matrix=rpc, encrypted_files_probe=Mock(), v0_objects=v0, v0_write_plan=p):
    probe = SimpleNamespace(**runpy.run_path(str(f.HERE / "v0_write_probe.py")))


def empty():
    obj = {"commit_id": "", "root_id": v0.ZERO, "repo_id": RID, "creator_name": "owner", "creator": v0.ZERO,
           "description": "Created library", "ctime": 1, "parent_id": None, "second_parent_id": None}
    obj["commit_id"] = m.v1.commit_id(json.dumps(obj).encode())
    return obj


def state():
    obj = empty()
    seed = m.State.__new__(m.State)
    seed.rows = {"Branch": [[1, RID, "master", obj["commit_id"]]], "RepoInfo": [[1, RID, "legacy", 1, 1]],
                 "RepoSize": [], "RepoFileCount": []}
    seed.history, seed.views, seed.trees = {p.PLAIN: []}, {}, {p.PLAIN: {"/": {}}}
    seed.symbols, seed.objects, seed.counters = {p.PLAIN: RID, "owner": "owner"}, {}, {}
    seed.expected, seed.indexed = {p.PLAIN: {23: m.plain_file(23)}}, {p.PLAIN: []}
    seed.remember(p.PLAIN, obj, None)
    return seed


class ObjectsTest(unittest.TestCase):
    def test_file_vector_preserves_large_size_and_hashes_only_block_ids(self):
        first = {"id": "0123456789abcdef0123456789abcdef01234567"}
        second = {"id": "a" * 40}
        blocks = [first, second, first]
        self.assertEqual(v0.file_id(blocks), "e2f8cf21acf3933885eaab122130f8778218fd1f")
        self.assertEqual(v0.file_data((1 << 32) + 15, blocks).hex(),
                         "00000001000000010000000f" + first["id"] + second["id"] + first["id"])
        self.assertNotEqual(v0.file_id(blocks), v0.file_id([first, first, second]))
        self.assertEqual(v0.file_id([]), v0.ZERO)
        with self.assertRaises(ValueError):
            v0.file_id([{"id": "ab"}])

    def test_directory_vector_uses_big_endian_bytes_and_little_endian_mode_for_hash(self):
        fid = "e2f8cf21acf3933885eaab122130f8778218fd1f"
        entries = {"docs": {"mode": 0o40755, "id": v0.ZERO}, "中文.txt": {"mode": v0.FILE, "id": fid}}
        oid, raw = v0.directory(entries)
        self.assertEqual(oid, "474e6073422a8c475b65dc055dce49f62b958573")
        self.assertEqual(raw, bytes.fromhex("00000003000081a4") + fid.encode()
                         + bytes.fromhex("0000000a") + "中文.txt".encode()
                         + bytes.fromhex("000041ed") + b"0" * 40 + bytes.fromhex("00000004") + b"docs")
        self.assertEqual(v0.directory({}), (v0.ZERO, b""))
        entries["docs"]["mode"] = v0.DIR
        self.assertNotEqual(v0.directory(entries)[0], oid)

    def test_downgrade_checks_path_ownership_root_parents_and_hash_before_writing(self):
        obj = empty()
        head = obj["commit_id"]
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            file = root / "seafile-data/storage" / v0.path("commits", RID, head)
            file.parent.mkdir(parents=True)
            for changes in (dict(parent_id=head), dict(second_parent_id=head), dict(root_id="1" * 40),
                            dict(repo_id="other"), dict(ctime=2), dict(version=2)):
                bad = json.dumps({**obj, "version": 1, **changes}).encode()
                file.write_bytes(bad)
                with self.assertRaises(ValueError):
                    v0.downgrade(root, RID, head)
                self.assertEqual(file.read_bytes(), bad)
            file.write_text(json.dumps(dict(obj, version=1)))
            self.assertEqual(v0.downgrade(root, RID, head), obj)
            self.assertEqual(json.loads(file.read_bytes()), obj)
            file.rename(root / "elsewhere")
            file.symlink_to(root / "elsewhere")
            with self.assertRaisesRegex(ValueError, "路径异常"):
                v0.downgrade(root, RID, head)

    def test_content_cuts_match_the_three_original_blocks(self):
        file = m.plain_file(p.LARGE)
        self.assertEqual(file["id"], "b988c51624e5b84686824b4ec470ffaa467b702c")
        self.assertEqual([(b["size"], b["id"]) for b in file["blocks"]], [
            (6291571, "dd029810ac2c06cca5b2223959cd426009a61940"),
            (10485760, "8375252a4e11ef4e3b07d1a36706b0328f1c75df"),
            (7339917, "3ee80e7f02d5de2a85fc747f2d9e885e469ab039"),
        ])

    def test_block_padding_digest_and_repeated_decryption(self):
        plain = m.plain_file(16)
        blocks = [dict(id="1" * 40, size=32, sha256="2" * 64)]
        file = dict(plain, id=v0.file_id(blocks), blocks=blocks)
        seed = state()
        seed.expected[p.PLAIN][16] = plain
        seed.expected[p.SEALED] = {}
        seed.register([16], [file])
        for bad in (dict(file, blocks=[dict(blocks[0], size=16)]), dict(file, sha256="0" * 64),
                    dict(file, id=plain["id"]), dict(file, blocks=[dict(blocks[0], sha256="3" * 64)])):
            with self.assertRaises(ValueError):
                seed.register([16], [bad])

    def test_probe_rejects_changed_or_removed_objects_and_an_error_in_place_of_key(self):
        with TemporaryDirectory() as tmp, patch.object(probe.files.identity, "digest", API.file_sha256):
            root = Path(tmp)
            obj = root / "blob"
            obj.write_bytes(b"abc")
            digest = API.file_sha256(obj)
            self.assertEqual(probe.changes(root, {}), {"blob": {"sha256": digest}})
            obj.write_bytes(b"abd")
            with self.assertRaises(rpc.MatrixError):
                probe.changes(root, {"blob": digest})
            obj.unlink()
            with self.assertRaises(rpc.MatrixError):
                probe.changes(root, {"blob": digest})
        raw = {"ret": None, "err_code": 500, "err_msg": "failure"}
        with self.assertRaises(rpc.MatrixError):
            probe.check_key(None, {}, raw, f.fx.first.compact(raw))


class ReplayTest(unittest.TestCase):
    def test_partial_index_checks_exact_file_header_and_residue(self):
        seed = state()
        file = seed.expected[p.PLAIN][23]
        block, = file["blocks"]
        path = v0.path("fs", RID, file["id"])
        added = {v0.path("blocks", RID, block["id"]): {"sha256": block["sha256"]},
                 path: {"sha256": sha256(v0.file_data(23, file["blocks"])).hexdigest()}}
        bad_size = {"sha256": sha256(v0.file_data(22, file["blocks"])).hexdigest()}
        for wrong in ({}, {**added, path: bad_size}, {**added, "extra": {}}):
            with self.assertRaises(ValueError):
                deepcopy(seed).apply(p.PLAIN, STEPS["partial"], wrong, seed.rows, [2, 2])
        with self.assertRaisesRegex(ValueError, "意外更改数据库"):
            deepcopy(seed).apply(p.PLAIN, STEPS["partial"], added, {}, [2, 2])
        self.assertIsNone(seed.apply(p.PLAIN, STEPS["partial"], added, seed.rows, [2, 2]))
        self.assertEqual(seed.objects.keys(), added.keys())
        self.assertEqual(seed.views[p.PLAIN]["root"], v0.ZERO)

    def test_first_directory_sets_repo_info_version_and_has_no_statistics(self):
        seed = state()
        step = STEPS["outer"]
        root, raw = v0.directory({p.OUTER: dict(id=v0.ZERO, mode=v0.DIR)})
        commit = dict(empty(), parent_id=empty()["commit_id"], root_id=root, ctime=2, description=step.description())
        head = commit["commit_id"] = m.v1.commit_id(json.dumps(commit).encode())
        rows = deepcopy(seed.rows)
        rows["Branch"][0][3] = head
        rows["RepoInfo"][0][3:5] = [2, 0]
        key = v0.path("commits", RID, head)
        added = {v0.path("fs", RID, root): {"sha256": sha256(raw).hexdigest()},
                 key: {"sha256": sha256(json.dumps(commit, ensure_ascii=False).encode()).hexdigest()}}
        # 父链、version 都不进入提交 ID，仍必须逐字核对。
        for bad in (dict(commit, version=0), dict(commit, parent_id=None)):
            wrong = {**added, key: {"sha256": sha256(json.dumps(bad, ensure_ascii=False).encode()).hexdigest()}}
            with self.assertRaises(ValueError):
                deepcopy(seed).apply(p.PLAIN, step, wrong, rows, [2, 2])
        write = seed.apply(p.PLAIN, step, added, rows, [2, 2])
        self.assertEqual(seed.rows, rows)
        self.assertFalse(write["scheduled"])
        self.assertIsNone(write["stats_head"])

    def test_compare_request_original_and_typed_frames_before_masking(self):
        req = [f.files.p.SET, "$sealed", "$owner", "$password"]
        symbols = {"sealed": RID, "owner": "owner", "password": "unit-test-only"}
        raw = {"ret": 0}
        call = {"text": f.fx.first.compact(raw), "typed": raw,
                "request": API.digest(f.cc.substitute(req, symbols))}
        case = f.record(API, "steps", "unlock", req, symbols, call, raw)
        self.assertEqual(case["request"], API.digest(req))
        self.assertNotIn(symbols["password"], rpc.canonical(case))
        for wrong in (dict(text=call["text"] + " "), dict(typed={"ret": 1}), dict(request=API.digest(req))):
            with self.assertRaises(ValueError):
                f.record(API, "steps", "unlock", req, symbols, {**call, **wrong}, raw)

    def test_step_coverage_and_c_handoff(self):
        self.assertEqual(sum(f.LENGTHS), 573)
        self.assertEqual(m.SIZES, (23, 17, p.LARGE, 0, 15, 16, 33, 49))
        self.assertFalse(p.writes("after_restart"))
        self.assertFalse(p.writes("verify"))
        for alias in p.ALIASES:
            steps = [w for a, w in p.writes("steps") if a == alias]
            self.assertEqual([w.label for w in steps if w.publishes],
                             ["outer", "inner", "empty", "upload", "cdc", "batch", "rename", "delete"])
            self.assertFalse(STEPS["rename"].schedule)
            self.assertEqual([w.method for a, w in p.writes("after_c_handoff") if a == alias], [p.PUT, p.POST])
        self.assertEqual(p.LOCKED.indexed, ())
        self.assertEqual(STEPS["partial"].indexed, (23,))

    def test_candidate_is_never_started_before_matching_two_c_copies(self):
        with patch.object(f, "prepare", return_value=Mock()), patch.object(f, "run_copy") as run, \
                patch.object(f, "compare", side_effect=ValueError("自比失败")):
            with self.assertRaisesRegex(ValueError, "自比失败"):
                f.run(API, "sqlite", Mock())
            self.assertEqual([call.args[-1] for call in run.call_args_list], [None, None])

    def test_both_copies_must_include_all_calls_and_seed(self):
        seed = SimpleNamespace(info={"database_sha256": "db", "storage": {}, "views": {},
                                     "process": {"container": "seed"},
                                     "cases": [dict(name="create-" + alias) for alias in p.ALIASES]})
        cases, stages = [], {}
        for phase, length in zip(f.PHASES, f.LENGTHS, strict=True):
            cases.extend(dict(phase=phase, name=f"{phase}-{n}") for n in range(length))
            writes = [dict(alias=a, label=s.label, root="root") for a, s in p.writes(phase) if s.publishes]
            stages[phase] = dict(before={}, views={}, writes=writes, files={}, storage={}, rows_sha256="db",
                                 other_sha256="other", counters_sha256="counters")
        copies = [dict(cases=cases, phases=stages, input_sha256=API.digest(["db", {}]),
                       processes=[dict(container=f"{n}-{phase}") for phase in f.PHASES]) for n in range(2)]
        self.assertEqual(f.compare(API, "sqlite", seed, copies), API.digest(cases))
        for bad in (dict(cases=cases[:-1]), dict(input_sha256="wrong"), dict(processes=copies[0]["processes"])):
            with self.assertRaises(ValueError):
                f.compare(API, "sqlite", seed, [copies[0], {**copies[1], **bad}])
        copies[1] = deepcopy(copies[1])
        copies[1]["phases"]["steps"]["writes"][0]["root"] = "different"
        with self.assertRaisesRegex(ValueError, "副本间目录"):
            f.compare(API, "sqlite", seed, copies)


if __name__ == "__main__":
    unittest.main()
