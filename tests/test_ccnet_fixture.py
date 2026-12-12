"""身份与账号回放的边界。只使用合成用户与本地冻结请求。"""

import copy
from contextlib import nullcontext
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import ccnet_fixture as fixture
    from . import read_rpc_matrix
    import sys
    with patch.dict(sys.modules, read_rpc_matrix=read_rpc_matrix):
        from . import ccnet_probe as probe
else:
    import ccnet_fixture as fixture
    import ccnet_probe as probe


def digest(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


class FixtureTest(unittest.TestCase):
    ids = {"groups": [11, 12, 13], "orgs": [17, 18]}
    repo = "99999999-9999-9999-9999-999999999999"
    partial = "88888888-8888-8888-8888-888888888888"

    def test_frozen_names_runtime_ids_and_splits(self):
        profile = fixture.account_profile(self.ids, self.repo, self.partial)
        for full, total in ((False, 66), (True, 98)):
            with self.subTest(full=full):
                rounds = fixture.phases(self.ids, self.partial, profile, full, full)
                before = rounds[0] + rounds[1]
                names = {s["name"]: s["request"] for phase in rounds for s in phase}
                methods = {s["request"][0] for s in before}
                self.assertEqual(sum(map(len, rounds)), total)
                self.assertEqual(len(names), total)
                self.assertTrue(methods >= fixture.ACCOUNTS)
                self.assertEqual(len(fixture.ACCOUNTS), 15)
                if full:
                    self.assertEqual(names["get-child"][1], 12)
                    self.assertEqual(names["missing-group"][1], 99999)
                    self.assertEqual(names["string-org-id"][1], "17")
                    self.assertEqual(names["isolated-from-org"][1], 18)
                    self.assertIn("seafile_list_repo_tokens_by_email", methods)
                else:
                    self.assertEqual(methods, fixture.ACCOUNTS)
                for phase in rounds:
                    batches = list(fixture.batches(phase))
                    self.assertEqual([s for steps, _ in batches for s in steps], phase)
                    for steps, checks in batches:
                        self.assertEqual(steps[-1].get("inspect", {}), checks)
                        self.assertFalse(any("inspect" in s for s in steps[:-1]))

    def test_mysql_literals_and_input_guard(self):
        statement = {"sql": "SELECT ?,?", "params": ["中'文", 12]}
        sql = fixture.mysql_sql(statement)
        self.assertNotIn("中'文", sql)
        self.assertEqual(sql, "SELECT _utf8mb4 X'" + "中'文".encode().hex() + "',12")
        with self.assertRaises(ValueError):
            fixture.mysql_sql({"sql": "SELECT 1", "params": [2]})
        with self.assertRaises(ValueError):
            fixture.account_profile(self.ids, self.repo, self.repo)
        with self.assertRaises(ValueError):
            fixture.frozen("v5/accounts.json", "0" * 64)

    def test_compare_rejects_reused_instances_and_mismatched_state(self):
        api = SimpleNamespace(digest=digest)
        seed = {"backend": "mysql", "container": "seed"}
        one = {"mysql_uuid": "m1", "processes": [{"container": "c1"}], "input_sha256": "same",
               "cases": [{"name": "r", "raw": "response", "inspect": {"role": "hash"}}]}
        two = {**copy.deepcopy(one), "mysql_uuid": "m2", "processes": [{"container": "c2"}]}
        self.assertEqual(fixture.compare(api, [one, two], seed), digest(one["cases"]))
        for changes in ({"mysql_uuid": "m1"}, {"processes": [{"container": "c1"}]},
                        {"input_sha256": "different"}, {"cases": []},
                        {"cases": [{"name": "r", "raw": "private"}]},
                        {"cases": [{"name": "r", "raw": "response", "inspect": {"role": "private"}}]}):
            with self.subTest(keys=changes.keys()), self.assertRaises(ValueError) as captured:
                fixture.compare(api, [one, {**two, **changes}], seed)
            self.assertNotIn("private", str(captured.exception))
        with self.assertRaises(ValueError):
            fixture.check_changes(api, one["cases"], 2)

    def test_candidate_must_not_be_the_original_even_if_its_factory_is_passed_directly(self):
        seed = {"backend": "sqlite", "config": "cfg", "image": "image", "sha256": "c" * 64}

        def original(root, db):
            return nullcontext(SimpleNamespace(evidence=seed))

        api = SimpleNamespace(CServer=original, storage_manifest=lambda root: {})
        with TemporaryDirectory() as tmp:
            for candidate in (original, lambda root, db: original(root, db)):
                with self.subTest(candidate=candidate), self.assertRaisesRegex(ValueError, "服务端身份"):
                    fixture.run_copy(api, Path(tmp), None, seed, [[]], candidate)

    def test_dynamic_fields_preserve_creation_time_and_password_changes(self):
        state = {}

        def record(stamp, char, changed):
            value = {"id": 103, "email": "added@example.test", "ctime": stamp,
                     "password": f"PBKDF2SHA256$10000${char * 64}${char * 64}"}
            body = {"ret": value}
            return probe.added_fields(json.dumps(body), body, copy.deepcopy(body), 100, state, changed=changed)

        first = record(200, "a", False)
        self.assertEqual(first, record(200, "a", False))
        self.assertEqual(first, record(200, "b", True))
        self.assertIn("added@example.test", first)
        self.assertNotIn("a" * 64, first)
        for stamp, char, change in ((50, "a", False), (201, "a", False), (200, "b", False),
                                    (200, "a", True), (200, "x", True)):
            with self.subTest(stamp=stamp, char=char, change=change), self.assertRaises(ValueError):
                record(stamp, char, change)


if __name__ == "__main__":
    unittest.main()
