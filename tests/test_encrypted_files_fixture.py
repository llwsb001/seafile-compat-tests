"""加密文件回放的负对照，不需要服务或本机的 libcrypto。"""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
import runpy
import secrets
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import encrypted_files_fixture as f, read_rpc_matrix as rpc
else:
    import encrypted_files_fixture as f
    import read_rpc_matrix as rpc

p, model = f.p, f.model
API = SimpleNamespace(REVISION=f.share.REVISION, canonical=rpc.canonical, digest=lambda v: rpc.sha(rpc.canonical(v)),
                      file_sha256=lambda path: sha256(path.read_bytes()).hexdigest())
with patch.dict(sys.modules, read_rpc_matrix=rpc, encrypted_files_plan=p, library_keys_probe=Mock(),
                repo_create_probe=SimpleNamespace(digest=API.file_sha256)):
    probe = SimpleNamespace(**runpy.run_path(str(f.PROBE)))


def describe(size):
    blocks = [{"id": str(i + 1) * 40, "size": (min(p.BLOCK, size - offset) // 16 + 1) * 16, "sha256": "8" * 64}
              for i, offset in enumerate(range(0, size, p.BLOCK))]
    oid = model.v1.sha1(model.file_data(size, blocks)) if size else model.v1.ZERO
    return {"id": oid, "size": size, "blocks": blocks, "sha256": sha256(p.sample(size)).hexdigest()}


class FilesTest(unittest.TestCase):
    def test_frozen_v5_input_and_write_cases(self):
        with TemporaryDirectory() as tmp:
            root, _, _ = f.keys.restore(API, Path(tmp), "sqlite", None)
            seed = model.State(API, root, None, f.keys.plan(API).symbols)
        self.assertEqual([v["version"] for v in seed.views.values()], [1, 2, 3, 4, 2, 4])
        for alias in p.ALIASES:
            steps = [s for s in p.writes("steps") if s.alias == alias and s.output]
            self.assertEqual({s.method for s in steps}, {p.POST, p.MULTI, p.PUT})
            self.assertTrue({0, 15, 16, 17} <= set(p.planned_sizes(alias, "steps")))
            self.assertEqual(p.planned_sizes(alias, "after_c_handoff"), [49])
        self.assertIn(p.BLOCK + 19, p.planned_sizes("v4", "steps"))
        self.assertFalse(any(p.writes("after_restart")))
        self.assertFalse(any(p.writes("verify")))
        cold = {w.label: w for w in p.cold()}
        self.assertEqual(cold["put-no-input"].error, p.NO_INPUT)
        self.assertEqual(cold["multi-cold"].error, p.LOCKED)
        self.assertEqual(cold["put-absent"].error, (503, "file does not exist"))

    def test_key_error_cannot_be_masked_by_dynamic_fields(self):
        obj = {"ret": {"key": secrets.token_hex(32), "iv": secrets.token_hex(16)}}
        for raw in ({**obj, "err_code": 500, "err_msg": "failure"}, {"ret": None}):
            with self.assertRaises(rpc.MatrixError):
                probe.key_check(None, {}, raw, f.first.compact(raw))

    def test_request_raw_response_and_decoded_are_checked_before_masking(self):
        symbols = {"v1": "id", "owner": "owner", "password": secrets.token_hex(16)}
        req = [p.SET, "$v1", "$owner", "$password"]
        expected = {"ret": 0}
        call = {"text": f.first.compact(expected), "typed": expected,
                "request": API.digest(f.cc.substitute(req, symbols))}
        item = f.record(API, "steps", "unlock", req, symbols, call, expected)
        self.assertEqual(item["request"], API.digest(req))
        self.assertNotIn(symbols["password"], rpc.canonical(item))
        for change in ({"text": call["text"] + " "}, {"typed": {"ret": 1}}, {"request": API.digest(req)}):
            with self.assertRaises(ValueError):
                f.record(API, "steps", "unlock", req, symbols, {**call, **change}, expected)

    def test_no_typed_multi_wrapper_but_exact_receipt(self):
        step = next(w for w in p.writes("steps") if w.label == "multi-v1")
        response = step.response({n: describe(n) for n in step.sizes})
        symbols = {"v1": "id", "owner": "owner"}
        req = step.request()
        call = {"text": f.first.compact(response), "typed": None,
                "request": API.digest(f.cc.substitute(req, symbols))}
        case = f.record(API, "steps", "multi", req, symbols, call, response)
        self.assertIsNone(case["decoded"])
        for change in ({"text": call["text"].replace("edge (1)", "edge")}, {"typed": response}):
            with self.assertRaises(ValueError):
                f.record(API, "steps", "multi", req, symbols, {**call, **change}, response)

    def test_order_padding_and_zero_bytes(self):
        for size in (0, 15, 16, 17, p.LARGE):
            model.verify_file(describe(size), size)
        item = describe(p.LARGE)
        item["blocks"].reverse()
        with self.assertRaises(ValueError):
            model.verify_file(item, p.LARGE)
        item = describe(16)
        item["blocks"][0]["size"] = 16
        with self.assertRaises(ValueError):
            model.verify_file(item, 16)
        with self.assertRaises(ValueError):
            model.verify_file({**describe(0), "id": "1" * 40}, 0)
        with self.assertRaises(ValueError):
            model.verify_file({**describe(16), "sha256": "9" * 64}, 16)

    def test_replay_rejects_changed_ciphertext_even_with_same_length(self):
        sample = describe(16)
        state = model.State.__new__(model.State)
        state.expected = {"v1": {}}
        state.register("v1", [16], [sample])
        different = deepcopy(sample)
        different["blocks"][0]["sha256"] = "7" * 64
        with self.assertRaisesRegex(ValueError, "对应关系"):
            state.register("v1", [16], [different])

    def test_partial_upload_keeps_just_the_first_file_and_block(self):
        step = next(w for w in p.writes("steps") if w.label == "multi-partial")
        self.assertEqual(step.indexed, (23,))
        state = model.State.__new__(model.State)
        file = describe(23)
        block, = file["blocks"]
        state.expected, state.indexed = {"v2": {23: file}}, {"v2": []}
        state.objects, state.symbols = {}, {"v2": "id"}
        key = model.path("blocks", "id", block["id"])
        added = {key: {"sha256": block["sha256"]},
                 model.path("fs", "id", file["id"]): {"fs": model.file_data(23, [block]).decode(), "sha256": "a" * 64}}
        for bad in ({}, {**added, key: {"sha256": "extra"}}, {**added, "extra": {}}):
            with self.assertRaises(ValueError):
                deepcopy(state).upload(step, bad, None, None)
        self.assertIsNone(state.upload(step, added, None, None))
        self.assertEqual(state.objects.keys(), added.keys())
        self.assertEqual(state.indexed["v2"], [file])

    def test_event_must_correspond_to_current_commit_and_time(self):
        write = {"repo": "id", "head": "b" * 40, "ctime": 2}
        for stamp in (1, 4):
            call = {"text": f.first.compact({"ret": {"ctime": stamp}}), "window": [3, 3]}
            with self.assertRaises(ValueError):
                f.event(write, [1, 3], call)
        raw = {"ret": {"ctime": 3, "content": "other"}}
        call = {"text": f.first.compact(raw), "window": [3, 3], "request": API.digest(p.POP), "typed": raw}
        expected = f.event(write, [1, 3], call)
        with self.assertRaises(ValueError):
            f.record(API, "steps", "pop", p.POP, {}, call, expected)

    def test_probe_keeps_earlier_blobs_and_decrypts_the_stored_ciphertext(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.dict(probe.describe.__globals__, encrypt=lambda *_: bytes(32)):
                probe.crypto.decrypt.return_value = p.sample(16)
                file = probe.describe(root, "id", 16, False, 4, None, None)
                block = probe.path(root, "blocks", "id", file["blocks"][0]["id"])
                obj = probe.path(root, "fs", "id", file["id"])
                for path in (block, obj):
                    path.parent.mkdir(parents=True)
                block.write_bytes(bytes(32))
                obj.write_bytes(probe.zlib.compress(model.file_data(16, file["blocks"])))
                self.assertEqual(probe.describe(root, "id", 16, True, 4, None, None), file)
                probe.crypto.decrypt.return_value = b"wrong"
                with self.assertRaises(rpc.MatrixError):
                    probe.describe(root, "id", 16, True, 4, None, None)
                files = {k: row["sha256"] for k, row in probe.changes(root, {}).items()}
                block.write_bytes(bytes(16))
                with self.assertRaises(rpc.MatrixError):
                    probe.changes(root, files)
                block.unlink()
                with self.assertRaises(rpc.MatrixError):
                    probe.changes(root, files)

    def test_candidate_does_not_start_before_self_comparison(self):
        fake = SimpleNamespace(symbols={})
        with patch.object(f.keys, "plan", return_value=fake), patch.object(f, "prepare", return_value=fake), \
                patch.object(f, "run_copy", return_value={}) as run, patch.object(f, "compare", side_effect=ValueError):
            with self.assertRaises(ValueError):
                f.run(API, "sqlite", Mock())
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(call.args[-1] is None for call in run.call_args_list))
