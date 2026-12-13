"""加密库协议、拒绝路径、脱敏、状态变更及回放次序的负对照。"""

from collections import Counter
from copy import deepcopy
import hashlib
import json
import secrets
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

if __package__:
    from . import encrypted_library_fixture as f, read_rpc_matrix as rpc
else:
    import encrypted_library_fixture as f
    import read_rpc_matrix as rpc

p, model = f.p, f.model
API = SimpleNamespace(REVISION=f.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())


class ProtocolTest(unittest.TestCase):
    def test_plan_and_per_write_isolation(self):
        plans = f.plan()
        self.assertEqual(list(plans), ["c_setup", *f.PHASES])
        self.assertEqual([len(v) for v in plans.values()], [10, 91, 30, 34, 31])
        self.assertEqual([sum("write" in i for i in v) for v in plans.values()], [3, 8, 0, 1, 0])
        self.assertEqual([sum("err_code" in i["raw"] for i in v) for v in plans.values()], [0, 41, 7, 7, 7])
        for items in plans.values():
            self.assertEqual(len({i["name"] for i in items}), len(items))
            batches = list(f.batches(items))
            self.assertEqual([i for batch in batches for i in batch], items)
            self.assertTrue(all(len(batch) == 1 or not any(i["request"][0] in p.WRITES for i in batch)
                                for batch in batches))
        writes = Counter(i["request"][0] for i in plans["steps"] if i["request"][0] in p.WRITES)
        self.assertEqual(writes, {p.CREATE: 8, p.EXPLICIT: 13, p.CHANGE: 10, p.UPGRADE: 13})
        named = {i["name"]: i for i in plans["steps"]}
        self.assertEqual(named["upgrade-wrong"]["raw"]["ret"], -1)
        self.assertEqual(named["wrong-hash-upgrade"]["raw"]["ret"], 1)
        self.assertEqual(named["unchanged-params"]["raw"], {"ret": 0})
        self.assertNotIn("write", named["unchanged-params"])
        self.assertEqual(named["explicit-algo"]["raw"]["err_msg"], "Unsupported encryption algothrims")

    def test_request_raw_bytes_and_python_are_independent(self):
        item = next(i for i in f.plan()["steps"] if i["name"] == "wrong-hash-upgrade")
        expected = item["raw"]
        request = f.cc.substitute(item["request"], {"legacy": str(uuid4()), "wrong": secrets.token_hex(16)})
        call = {"request": API.digest(request), "text": f.first.compact(expected), "typed": f.decoded(expected)}
        case = f.record(API, "steps", item, request, call, expected, expected)
        self.assertEqual(case["request"], API.digest(item["request"]))
        self.assertEqual(case["error"], 503)
        for change in ({"request": API.digest(item["request"])}, {"text": call["text"] + " "},
                       {"text": f.first.compact({**expected, "ret": -1})}, {"typed": {"ret": 1}}):
            with self.assertRaises(ValueError):
                f.record(API, "steps", item, request, {**call, **change}, expected, expected)

    def test_dynamic_fields_never_reach_cases_and_keys_survive_restart(self):
        item = p.key("reopen", "legacy")
        state = SimpleNamespace(symbols={"legacy": str(uuid4())}, keys={})
        request = f.cc.substitute(item["request"], state.symbols)
        reference = None
        for _ in range(2):
            material = {"key": secrets.token_hex(32), "iv": secrets.token_hex(16)}
            call = {"text": f.first.compact({"ret": material}), "typed": {"ret": material},
                    "request": API.digest(request)}
            if reference is not None:
                with self.assertRaisesRegex(ValueError, "数据密钥"):
                    f.response(item, call, state, [], [])
                state.keys.clear()
            raw, stable = f.response(item, call, state, [], [])
            case = f.record(API, "verify", item, request, call, raw, stable)
            self.assertFalse(any(value in API.canonical(case) for value in material.values()))
            if reference is not None:
                self.assertEqual(case, reference)
            reference = case

    def test_event_must_follow_the_correct_commit_once(self):
        rid, head = str(uuid4()), "0" * 40
        state = SimpleNamespace(symbols={"legacy": rid})
        write = {"repo": rid, "head": head, "ctime": 11, "event_ctime": None}
        item = p.step("change-event", p.POP, kind="event", alias="legacy")
        value = {"content": json.dumps({"msg_type": "repo-update", "repo_id": rid, "commit_id": head}), "ctime": 11}
        call = {"window": [12, 12], "text": f.first.compact({"ret": value})}
        for stamp in (10, 13):
            with self.assertRaises(ValueError):
                f.response(item, {**call, "text": f.first.compact({"ret": {**value, "ctime": stamp}})},
                           state, [write], [[10, 12]])
        raw, _ = f.response(item, call, state, [write], [[10, 12]])
        self.assertEqual(raw, {"ret": value})
        with self.assertRaises(ValueError):
            f.response(item, call, state, [write], [[10, 12]])


class StorageTest(unittest.TestCase):
    def test_rotation_and_upgrade_preserve_distinct_fields(self):
        old = {"key": secrets.token_hex(48), "magic": secrets.token_hex(32), "salt": secrets.token_hex(32)}
        new = {**old, "key": secrets.token_hex(48), "magic": secrets.token_hex(32)}
        changed = model.crypto("legacy", p.CHANGE, [], new, old, {})
        upgraded = {"key": changed["key"], "salt": changed["salt"], "pwd_hash": secrets.token_hex(32)}
        result = model.crypto("legacy", p.UPGRADE, p.upgrade("legacy"), upgraded, changed, {})
        self.assertNotIn("magic", result)
        self.assertEqual((result["pwd_hash_algo"], result["pwd_hash_params"]), p.PBKDF2)
        for field in ("key", "magic"):
            with self.assertRaises(ValueError):
                model.crypto("legacy", p.CHANGE, [], {**new, field: old[field]}, old, {})
        for field, size in (("key", 48), ("salt", 32)):
            with self.assertRaises(ValueError):
                model.crypto("legacy", p.UPGRADE, p.upgrade("legacy"),
                             {**upgraded, field: secrets.token_hex(size)}, changed, {})

    def test_explicit_material_and_field_formats(self):
        symbols = {k: secrets.token_hex(n) for k, n in (("magic", 32), ("wrapped", 48), ("salt", 32))}
        obj = {"magic": symbols["magic"], "key": symbols["wrapped"], "salt": symbols["salt"]}
        model.crypto("explicit", p.EXPLICIT, [], obj, {}, symbols)
        for bad in (None, "", "F" * 64, "g" * 64, secrets.token_hex(32)):
            with self.assertRaises(ValueError):
                model.crypto("explicit", p.EXPLICIT, [], {**obj, "salt": bad}, {}, symbols)

    def test_only_upgrade_revokes_paired_and_unpaired_tokens(self):
        state = model.State.__new__(model.State)
        state.tokens = {"legacy": [secrets.token_hex(20), secrets.token_hex(20)], "plain": [secrets.token_hex(20)]}
        rid, other = str(uuid4()), str(uuid4())
        paired, unpaired = state.tokens["legacy"]
        control, = state.tokens["plain"]
        state.rows = {
            "RepoUserToken": [[1, rid, p.OWNER, paired], [2, rid, p.OTHER, unpaired], [3, other, p.OWNER, control]],
            "RepoTokenPeerInfo": [[1, paired], [2, control]], "RepoSize": [[1, rid, 69, "original"]],
            "Branch": [[1, rid, "master", "original"]], "RepoInfo": [[1, rid, "legacy", 1]],
        }
        original = deepcopy(state.rows)
        state.update_rows("legacy", p.CHANGE, {"repo": rid, "head": "changed", "ctime": 2})
        self.assertEqual(state.token_counts(), {"legacy": 2, "peer": 1, "control": 1})
        state.update_rows("legacy", p.UPGRADE, {"repo": rid, "head": "upgraded", "ctime": 3})
        self.assertEqual(state.token_counts(), {"legacy": 0, "peer": 0, "control": 1})
        self.assertEqual(state.rows["RepoSize"], original["RepoSize"])
        self.assertEqual(state.rows["Branch"], [[1, rid, "master", "upgraded"]])

    def test_wrong_object_id_or_path_fails(self):
        rid, data = str(uuid4()), b"fixture"
        oid = model.v1.sha1(data)
        objects = {model.path("blocks", rid, oid): data.hex()}
        self.assertEqual(model.take(objects.copy(), "blocks", rid, oid), data)
        with self.assertRaises(ValueError):
            model.take(objects.copy(), "blocks", str(uuid4()), oid)
        with self.assertRaises(ValueError):
            model.take({model.path("blocks", rid, oid): b"changed".hex()}, "blocks", rid, oid)


class OrderingTest(unittest.TestCase):
    def test_candidate_waits_for_two_independent_c_results(self):
        for backend in ("sqlite", "mysql"):
            with patch.object(f, "prepare"), patch.object(f, "run_copy") as copy, \
                    patch.object(f, "compare", side_effect=ValueError("自比拒绝")):
                with self.assertRaisesRegex(ValueError, "自比拒绝"):
                    f.run(API, backend, object())
                self.assertEqual([call.args[-1] for call in copy.call_args_list], [None, None])

    def test_unverified_revision_rejected_before_setup(self):
        with patch.object(f, "prepare") as setup, self.assertRaises(ValueError):
            f.run(SimpleNamespace(REVISION="other"), "sqlite")
        setup.assert_not_called()


if __name__ == "__main__":
    unittest.main()
