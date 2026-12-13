"""加密库的负对照。libcrypto 与真实客户端在独立镜像内另做双端回放。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
import secrets
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import library_keys_fixture as fixture, read_rpc_matrix as rpc
else:
    import library_keys_fixture as fixture
    import read_rpc_matrix as rpc

API = SimpleNamespace(REVISION=fixture.share.REVISION, digest=lambda v: rpc.sha(rpc.canonical(v)),
                      file_sha256=lambda p: hashlib.sha256(p.read_bytes()).hexdigest())
with patch.dict(sys.modules, read_rpc_matrix=rpc), patch("ctypes.CDLL"):
    ccnet = SimpleNamespace(**runpy.run_path(str(fixture.HERE / "ccnet_probe.py")))
    with patch.dict(sys.modules, ccnet_probe=ccnet):
        probe = SimpleNamespace(**runpy.run_path(str(fixture.HERE / "library_keys_probe.py")))


def specimen(version):
    rid = fixture.repo("handoff", version)
    obj = dict(zip(probe.GENERATED, [rid, secrets.token_hex(12), version, secrets.token_hex(32),
                                    secrets.token_hex(48), secrets.token_hex(32) if version >= 3 else None,
                                    None, None, None], strict=True))
    return {"version": version, "repo": rid}, obj


def copy_record(spec, suffix):
    return {"processes": [{"container": phase + suffix} for phase in fixture.PHASES],
            "phases": dict.fromkeys(fixture.PHASES), "input_sha256": "identical", "mysql_uuid": suffix,
            "cases": [{"name": it["name"], "phase": phase, "request": it["request_id"]}
                      for phase in fixture.PHASES for it in spec.steps[phase]]}


class LibraryKeysTest(unittest.TestCase):
    def test_frozen_plan_and_restore(self):
        steps = fixture.plan(API).steps
        self.assertEqual([len(batch) for batch in steps.values()], [18, 87, 17, 15, 12])
        self.assertEqual(sum(i["frozen"] for b in steps.values() for i in b), 70)
        self.assertEqual({i["decrypt"]["version"] for i in steps["steps"] if i.get("decrypt")}, {1, 2, 3, 4})
        self.assertEqual([i["version"] for i in steps["after_c_handoff"] if i["request"][0] == fixture.CREATE],
                         [2, 3, 4])
        with TemporaryDirectory() as tmp:
            root, snapshot, _ = fixture.restore(API, Path(tmp), "sqlite", None)
            self.assertIsNone(snapshot)
            _, _, _, files = fixture.state(API, root, None)
            self.assertEqual(sum(f.startswith("blocks/") for f in files), 6)
        with patch.object(fixture, "EXPECTED", "bad"), self.assertRaisesRegex(ValueError, "摘要"):
            fixture.plan(API)
        with TemporaryDirectory() as tmp, patch.object(fixture, "ARCHIVE", "bad"), self.assertRaisesRegex(
                ValueError, "摘要"):
            fixture.restore(API, Path(tmp), "sqlite", None)

    def test_v1_only_validates_defined_prefix_and_never_exports_it(self):
        item, obj = specimen(1)
        prefix = bytes.fromhex(obj["magic"][:32])
        with patch.dict(probe.generated.__globals__, derive=lambda *_: (prefix, b""),
                        decrypt=lambda *_: secrets.token_bytes(32)):
            for _ in range(2):
                obj["magic"] = prefix.hex() + secrets.token_hex(16)
                self.assertIsNone(probe.generated(item, obj, obj["passwd"], set()))
            obj["magic"] = bytes(b ^ 1 for b in prefix).hex() + obj["magic"][32:]
            with self.assertRaisesRegex(rpc.MatrixError, "校验值"):
                probe.generated(item, obj, obj["passwd"], set())

    def test_dynamic_fields_order_and_freshness(self):
        item, obj = specimen(4)
        key = bytes.fromhex(obj["magic"])
        secret = secrets.token_bytes(32)
        with patch.dict(probe.generated.__globals__, derive=lambda *_: (key, b""), decrypt=lambda *_: secret):
            seen = set()
            saved = probe.generated(item, obj, obj["passwd"], seen)
            self.assertEqual(set(saved), {"magic", "random-key", "salt"})
            for invalid in (dict(reversed(obj.items())), {**obj, "pwd-hash": ""},
                            {**obj, "enc-version": 4.0}, {**obj, "salt": None},
                            {**obj, "random-key": obj["random-key"][:-2]}, {**obj, "repo-id": ""}):
                with self.assertRaises(rpc.MatrixError):
                    probe.generated(item, invalid, obj["passwd"], set())
            with self.assertRaisesRegex(rpc.MatrixError, "重复"):
                probe.generated(item, {**obj, "salt": secrets.token_hex(32)}, obj["passwd"], seen)
            with patch.dict(probe.generated.__globals__, decrypt=lambda *_: secrets.token_bytes(32)):
                with self.assertRaisesRegex(rpc.MatrixError, "重复"):
                    probe.generated(item, obj, obj["passwd"], seen)

    def test_frozen_block_and_key_are_both_checked(self):
        key, iv = secrets.token_hex(32), secrets.token_hex(16)
        value = {"key": key, "iv": iv}
        plain = secrets.token_bytes(32)
        expected = {"key_sha256": rpc.sha(key), "iv_sha256": rpc.sha(iv),
                    "plaintext_sha256": hashlib.sha256(plain).hexdigest()}
        item = {"decrypt": {"version": 3, "block": "sample", "plaintext_sha256": expected["plaintext_sha256"]},
                "expected": {"decryption": expected}}
        with TemporaryDirectory() as tmp, patch.dict("os.environ", SEAFILE_DATA_DIR=tmp), patch.dict(
                probe.keys.__globals__, decrypt=lambda *_: plain):
            (Path(tmp) / "sample").write_bytes(b"ciphertext")
            projected = probe.keys(item, value, {}, None)
            self.assertEqual(projected, {"key": {"length": 64}, "iv": {"length": 32}})
            for wrong in (dict(reversed(value.items())), {**value, "iv": secrets.token_hex(16)},
                          {**value, "key": secrets.token_hex(32)}, {**value, "iv": "x" * 32}):
                with self.assertRaises(rpc.MatrixError):
                    probe.keys(item, wrong, {}, None)
            item["decrypt"]["plaintext_sha256"] = "bad"
            with self.assertRaisesRegex(rpc.MatrixError, "解密"):
                probe.keys(item, value, {}, None)

    def test_dynamic_success_cannot_hide_an_error_during_redaction(self):
        steps = fixture.plan(API).steps["steps"]
        for field in ("generate", "decrypt", "derived"):
            item = next(i for i in steps if i.get(field))
            value = specimen(4)[1] if field == "generate" else {"key": secrets.token_hex(32),
                                                                "iv": secrets.token_hex(16)}
            error = {"error": "unexpected"}
            for raw, typed in (({"ret": value, "err_code": 500, "err_msg": error["error"]}, error),
                               ({"ret": value}, error), ({"ret": None}, {"ret": None})):
                result = (json.dumps(raw, separators=(",", ":")), raw, typed)
                with self.subTest(field=field), patch.dict(probe.execute.__globals__, call=lambda *_: result), \
                        self.assertRaisesRegex(rpc.MatrixError, "动态对象"):
                    probe.execute(None, item, {}, set(), None)

    def test_raw_frame_and_client_decoding_are_separately_checked(self):
        item = fixture.plan(API).steps["steps"][0]
        raw, typed = item["expected"]["raw"], item["expected"]["python"]
        text = json.dumps(raw, separators=(",", ":"))
        for bad in ((text + " ", raw, typed), (text, raw, {"ret": -1}),
                    (text, {**raw, "err_code": 500}, typed)):
            with patch.dict(probe.execute.__globals__, call=lambda *_: bad), self.assertRaises(rpc.MatrixError):
                probe.execute(None, item, {}, set(), None)
        with patch.dict(probe.execute.__globals__, call=lambda *_: (text, raw, typed)):
            record = probe.execute(None, item, {}, set(), None)
            self.assertEqual(record["error"], 503)
            self.assertEqual(record["raw"], API.digest(raw))
            self.assertEqual(record["decoded"], API.digest(typed))

    def test_handoff_cannot_change_old_rows_objects_or_counters(self):
        before = ({table: [[1, "old"]] for table in fixture.WRITES}, "unchanged",
                  dict.fromkeys(fixture.WRITES, 2), {"old": "untouched"})
        rows, other, counters, files = deepcopy(before)
        commits = {}
        for version in (2, 3, 4):
            rid, oid = fixture.repo("handoff", version), str(version) * 40
            for table in fixture.WRITES:
                rows[table].append([version, rid, "master", oid])
                counters[table] += 1
            commits[rid] = {"enc_version": version, "encrypted": "true", "parent_id": None, "root_id": "0" * 40}
            files[f"commits/{rid}/{oid[:2]}/{oid[2:]}"] = "new"
        after = (rows, other, counters, files)
        with patch.object(fixture.fx, "commit", lambda root, repo, oid: commits[repo]):
            fixture.created(None, before, after, "handoff")
            for index, field in ((0, "Repo"), (2, "Branch"), (3, "old")):
                changed = deepcopy(after)
                changed[index][field] += [[5, "unexpected"]] if index == 0 else (1 if index == 2 else "extra")
                with self.assertRaises(ValueError):
                    fixture.created(None, before, changed, "handoff")

    def test_never_run_candidate_when_oracles_disagree(self):
        spec = fixture.plan(API)
        first, second = copy_record(spec, "A"), copy_record(spec, "B")
        seed = SimpleNamespace(info={"process": {"container": "seed"}})
        fixture.compare(API, "mysql", seed, spec, [first, second])
        for field in ("input_sha256", "mysql_uuid", "processes", "cases"):
            changed = deepcopy(second)
            if field == "input_sha256":
                changed[field] = "different"
            elif field == "cases":
                changed[field].pop()
            else:
                changed[field] = first[field]
            with self.assertRaises(ValueError):
                fixture.compare(API, "mysql", seed, spec, [first, changed])
        second["cases"][-1]["decoded"] = "bad"
        candidate = Mock()
        with patch.object(fixture, "prepare", return_value=seed), patch.object(
                fixture, "run_copy", side_effect=[first, second]) as run, self.assertRaisesRegex(ValueError, "decoded"):
            fixture.run(API, "sqlite", candidate)
        self.assertEqual(run.call_count, 2)
        candidate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
