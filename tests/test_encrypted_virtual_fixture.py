"""加密虚拟库请求、继承、发布、缓存、重启、原版接管的负对照。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

if __package__:
    from . import encrypted_virtual_fixture as f, read_rpc_matrix as rpc
else:
    import encrypted_virtual_fixture as f
    import read_rpc_matrix as rpc

s, m = f.spec, f.model
API = SimpleNamespace(REVISION=f.share.REVISION, canonical=rpc.canonical,
                      digest=lambda x: rpc.sha(rpc.canonical(x)),
                      file_sha256=lambda p: hashlib.sha256(p.read_bytes()).hexdigest())


def item_named(name):
    return next(i for i in f.plan()["steps"] if i["name"] == name)


class ProtocolTest(unittest.TestCase):
    def test_plan_coverage_and_no_grouping_writes(self):
        profile = f.plan()
        self.assertEqual(list(profile), ["c_setup", *f.PHASES])
        self.assertEqual([len(v) for v in profile.values()], [10, 108, 43, 81, 46])
        self.assertEqual([sum("err_code" in i["raw"] for i in v) for v in profile.values()], [0, 27, 6, 12, 6])
        self.assertEqual({i["capture"] for i in profile["steps"] if "capture" in i}, set(s.VIEWS))
        for items in profile.values():
            self.assertEqual(len(items), len({i["name"] for i in items}))
            batches = list(f.batches(items))
            self.assertEqual([i for batch in batches for i in batch], items)
            self.assertTrue(all(len(batch) == 1 or not any(i["request"][0] in s.WRITES for i in batch)
                                for batch in batches))
        self.assertEqual(item_named("v1-before-path")["raw"]["err_code"], 503)
        self.assertEqual(item_named("wrong-before-path")["raw"]["err_code"], 500)
        self.assertEqual(item_named("reuse-before-password")["raw"], {"ret": "$magic2"})
        self.assertEqual(item_named("revoked-user-keeps-group")["raw"], {"ret": "r"})
        self.assertEqual(item_named("unshared-user")["raw"], {"ret": None})
        self.assertEqual(item_named("share-nested-reuse")["raw"], {"ret": "$nested"})

    def test_key_and_iv_must_match_origin_but_raw_value_is_not_stored(self):
        state = SimpleNamespace(symbols={"argon": str(uuid4())}, keys={})
        item = item_named("argon-key")
        req = f.cc.substitute(item["request"], state.symbols)
        key = {"iv": secrets.token_hex(16), "key": secrets.token_hex(32)}
        state.expected_keys = {"v4-argon2id": (rpc.sha(key["key"]), rpc.sha(key["iv"]))}
        call = {"request": API.digest(req), "text": f.first.compact({"ret": dict(key=key["key"], iv=key["iv"])}),
                "typed": {"ret": key}}
        raw, stable = f.response(item, call, state, [], None)
        self.assertEqual(set(state.keys), {"v4-argon2id"})
        case = f.lib.record(API, "steps", item, req, call, raw, stable)
        self.assertTrue(all(v not in API.canonical(case) for v in [*key.values(), state.symbols["argon"]]))
        for change in ({"request": "other"}, {"text": call["text"] + " "}, {"typed": {"ret": None}},
                       {"text": f.first.compact(dict(raw, err_code=500))}):
            with self.assertRaises(ValueError):
                f.lib.record(API, "steps", item, req, {**call, **change}, raw, stable)
        for name in ("iv", "key"):
            wrong = dict(key, **{name: secrets.token_hex(len(key[name]) // 2)})
            with self.assertRaisesRegex(ValueError, "数据密钥"):
                f.response(item, {"text": json.dumps({"ret": wrong})}, state, [], None)

    def test_matching_wrong_keys_for_origin_and_view_are_rejected_before_redaction(self):
        good = {"key": secrets.token_hex(32), "iv": secrets.token_hex(16)}
        expected = {"v3": (rpc.sha(good["key"]), rpc.sha(good["iv"]))}
        for fields in (("key",), ("iv",), ("key", "iv")):
            wrong = dict(good, **{field: secrets.token_hex(len(good[field]) // 2) for field in fields})
            call = {"text": f.first.compact({"ret": wrong}), "typed": {"ret": wrong}}
            state = SimpleNamespace(symbols={}, keys={}, expected_keys=expected)
            for name in ("magic3-key", "v3-key"):
                with self.subTest(name=name, fields=fields), self.assertRaisesRegex(ValueError, "数据密钥"):
                    f.response(item_named(name), call, state, [], None)
            self.assertFalse(state.keys)

    def test_frozen_decryption_expectations_are_complete_and_consistent(self):
        profile = f.keys.plan(API)
        self.assertEqual(set(m.frozen_keys(profile)), set(s.ORIGINS) - {"plain"})
        steps = profile.steps["steps"]
        sample = next(i for i in steps if i.get("decrypt") and i["request"][1] == profile.symbols["v4"])
        with patch.dict(sample["expected"]["decryption"], iv_sha256="0" * 64), self.assertRaises(ValueError):
            m.frozen_keys(profile)
        profile.steps["steps"] = [i for i in steps if not i.get("decrypt")]
        with self.assertRaises(ValueError):
            m.frozen_keys(profile)

    def test_bad_reference_or_input_digest_stops_before_start(self):
        with patch.object(f, "prepare") as prepare:
            for bad in (dict(REVISION="different"), dict(file_sha256=lambda _: "wrong")):
                with self.assertRaises(ValueError):
                    f.run(SimpleNamespace(**{**vars(API), **bad}), "sqlite")
            with self.assertRaises(ValueError):
                f.run(API, "other")
            prepare.assert_not_called()


class ObjectTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root, db, _ = f.keys.restore(API, Path(tmp.name), "sqlite", None)
        self.state = m.State(API, root, db)
        self.origin = self.state.origins["v4-argon2id"]
        self.origin["team"] = "a" * 40
        self.rid = str(uuid4())
        self.item = item_named("group-creates")
        self.request = f.cc.substitute(self.item["request"], self.state.symbols)
        self.call = {"text": json.dumps({"ret": self.rid}), "window": [20, 21]}
        self.obj = f.base.initial_commit(self.rid, self.origin["team"], "team", "team", 21)
        self.obj.pop("no_local_history")
        self.obj.pop("version")
        self.source = self.state.commits["v4-argon2id"]
        self.obj.update(m.encryption(self.source, {"pwd_hash": secrets.token_hex(32)}),
                        no_local_history=1, version=1)
        self.head = self.obj["commit_id"]
        self.rows = {"Branch": [[1, self.rid, "master", self.head]]}

    def publish(self, fields, extra=None):
        added = {m.model.path("commits", self.rid, self.head): json.dumps(fields).encode().hex(), **(extra or {})}
        state = deepcopy(self.state)
        state.apply(self.item, self.request, self.call, self.rows, added)
        return state

    def test_original_owner_storage_mapping_and_group(self):
        state = self.publish(self.obj)
        self.assertEqual(f.target(state.rows, "VirtualRepo", self.rid)[2:],
                         [self.origin["repo"], "/team", self.origin["head"]])
        self.assertEqual(f.target(state.rows, "RepoOwner", self.rid)[2:], [s.OWNER])
        self.assertEqual(f.target(state.rows, "RepoGroup", self.rid)[2:], [2, s.OWNER, "r"])
        self.assertEqual(f.target(state.rows, "RepoSize", self.rid)[2:], [69, self.head])
        self.assertEqual(f.target(state.rows, "RepoFileCount", self.rid)[2], 1)
        self.assertEqual(state.views["argon"]["root"], self.origin["team"])
        raw, stable = f.response(item_named("argon-repo"), {}, state, [], None)
        self.assertTrue(raw["ret"]["is-virtual"])
        self.assertEqual(raw["ret"]["store-id"], self.origin["repo"])
        for k in ("pwd_hash", "key", "salt"):
            self.assertTrue(self.obj[k] not in API.canonical([stable, state.views]))

    def test_original_check_field_or_wrong_metadata_rejected(self):
        for key, invalid in (
            ("pwd_hash", self.source["pwd_hash"]), ("pwd_hash", "bad"), ("pwd_hash_params", "2,1024,3"),
            ("key", secrets.token_hex(48)), ("salt", secrets.token_hex(32)), ("enc_version", 3),
            ("parent_id", self.origin["head"]), ("root_id", self.origin["root"]), ("repo_name", "wrong"),
            ("creator_name", s.READER), ("ctime", 22),
        ):
            with self.subTest(field=key), self.assertRaises(ValueError):
                self.publish({**self.obj, key: invalid})
        with self.assertRaisesRegex(ValueError, "多余对象"):
            self.publish(self.obj, {"fs/extra": "00"})
        with self.assertRaisesRegex(ValueError, "被覆盖"):
            self.state.receive({next(iter(self.state.files)): "ff"})

    def test_control_and_magic_have_distinct_commit_members(self):
        self.assertEqual(m.encryption(self.state.commits["plain"], {}), {"encrypted": "true", "enc_version": 0})
        for alias in ("v2", "v3", "v4"):
            source = self.state.commits[alias]
            fields = m.encryption(source, {"magic": secrets.token_hex(32)})
            self.assertEqual("salt" in fields, alias != "v2")
            self.assertNotIn("pwd_hash", fields)
            self.assertTrue(fields["key"] == source["key"])
            with self.assertRaises(ValueError):
                m.encryption(source, source)


def report(index, profile):
    phases = {}
    sequence = f.sequence(profile)
    for phase in sequence:
        handoff = phase in sequence[2:]
        phases[phase] = {
            "views": {k: {"repo": f"{index}-{k}"} for k in s.VIEWS},
            "origins": dict.fromkeys(s.ORIGINS, "source"), "commits": [1, 2] if phase == sequence[2] else [],
            "storage": {"commits": 46 if handoff else 44}, "rows_sha256": "rows",
            "other_sha256": "unchanged", "counters_sha256": "counters"}
    count = 3 if sequence == f.BEFORE else 2
    return {"processes": [{"container": f"{index}-{p}", "sha256": "rust" if index == 2 and i < count else "c"}
                          for i, p in enumerate(sequence)], "phases": phases,
            "cases": [{"phase": p, "name": p + "-" + i["name"], "method": i["request"][0]}
                      for p in sequence for i in profile[p]],
            "mysql_uuid": f"sql-{index}", "input_sha256": "snapshot"}


class CopiesTest(unittest.TestCase):
    def test_both_modes_have_identical_calls_and_different_cutover(self):
        default, alternate = f.plan(), f.plan(write_before_handoff=True)
        self.assertEqual(default, f.plan(write_before_handoff=False))
        self.assertEqual(list(default.values()), list(alternate.values()))
        self.assertEqual(f.sequence(default), ("steps", "after_restart", "after_c_handoff", "verify"))
        self.assertEqual(f.sequence(alternate), ("steps", "after_restart", "before_c_handoff", "verify"))
        with self.assertRaises(ValueError):
            f.plan(write_before_handoff="false")
        with self.assertRaises(ValueError):
            f.sequence({**alternate, "after_c_handoff": []})
        seed = SimpleNamespace(info={"process": {"container": "setup", "sha256": "c"}})
        for profile, third in ((default, "c"), (alternate, "rust")):
            copies = [report(n, profile) for n in range(3)]
            self.assertEqual([p["sha256"] for p in copies[2]["processes"]], ["rust", "rust", third, "c"])
            self.assertEqual(f.compare(API, "sqlite", seed, profile, copies), API.digest(copies[0]["cases"]))
            for index, stage, wrong in ((0, 2, "rust"), (1, 3, "rust"), (2, 0, "c"), (2, 1, "another"),
                                        (2, 2, "c" if third == "rust" else "rust"), (2, 3, "rust")):
                bad = deepcopy(copies)
                bad[index]["processes"][stage]["sha256"] = wrong
                with self.assertRaisesRegex(ValueError, "进程"):
                    f.compare(API, "sqlite", seed, profile, bad)
            bad = deepcopy(copies)
            phase = f.sequence(profile)[2]
            bad[-1]["phases"][phase]["commits"] = []
            with self.assertRaisesRegex(ValueError, "续写"):
                f.compare(API, "sqlite", seed, profile, bad)

    def test_missing_method_reused_process_or_restart_drift_rejected(self):
        profile = f.plan()
        seed = SimpleNamespace(info={"process": {"container": "setup", "sha256": "c"}})
        copies = [report(n, profile) for n in range(3)]
        self.assertEqual(f.compare(API, "mysql", seed, profile, copies), API.digest(copies[0]["cases"]))
        for key, value in (("processes", copies[0]["processes"]), ("mysql_uuid", "sql-1"),
                           ("input_sha256", "other"), ("cases", copies[2]["cases"][:-1]),
                           ("phases", copies[1]["phases"])):
            with self.assertRaises(ValueError):
                f.compare(API, "mysql", seed, profile, [*copies[:2], {**copies[2], key: value}])
        for key, value in (("views", {}), ("origins", {}), ("storage", {}), ("commits", [1]),
                           ("rows_sha256", "other"), ("counters_sha256", "other"), ("other_sha256", "other")):
            altered = deepcopy(copies)
            altered[-1]["phases"]["after_restart"][key] = value
            with self.assertRaises(ValueError):
                f.compare(API, "mysql", seed, profile, altered)

    def test_candidates_start_only_after_originals_agree(self):
        for mode in (False, True):
            with patch.object(f, "prepare", return_value=SimpleNamespace(info={})), \
                    patch.object(f, "run_copy", return_value={}) as run, \
                    patch.object(f, "compare", side_effect=ValueError("不同")):
                with self.assertRaisesRegex(ValueError, "不同"):
                    f.run(API, "sqlite", object(), write_before_handoff=mode)
                self.assertEqual(run.call_count, 2)
                self.assertTrue(all(c.args[-1] is None for c in run.call_args_list))
                self.assertTrue(all(c.args[2] == f.plan(write_before_handoff=mode) for c in run.call_args_list))


if __name__ == "__main__":
    unittest.main()
