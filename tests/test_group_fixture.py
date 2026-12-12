"""冻结场景的回放次序、原版接管、动态值与失败断言。"""

from contextlib import nullcontext
import copy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import group_fixture as fixture
    from . import read_rpc_matrix
    with patch.dict(sys.modules, read_rpc_matrix=read_rpc_matrix):
        from . import ccnet_probe
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe):
            from . import group_probe as probe
else:
    import group_fixture as fixture
    import group_probe as probe


class GroupFixtureTest(unittest.TestCase):
    rid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"

    def test_all_methods_before_handoff_and_no_reordered_or_duplicated_steps(self):
        for part, shares, total, count in (("groups", False, 85, 25), ("groups", True, 100, 30),
                                           ("organizations", False, 89, 23)):
            with self.subTest(part=part, shares=shares):
                selected = fixture.profiles(part, self.rid, shares)
                methods, seen = set(), 0
                for spec in selected.values():
                    names = set()
                    for phase in fixture.PHASES:
                        steps = spec.get(phase, [])
                        batches = list(fixture.split(steps))
                        self.assertEqual([s for batch in batches for s in batch], steps)
                        for batch in batches:
                            self.assertFalse(any("inspect" in s or "capture" in s for s in batch[:-1]))
                        for step in steps:
                            self.assertNotIn(step["name"], names)
                            names.add(step["name"])
                            if phase in ("steps", "after_restart"):
                                methods.add(step["request"][0])
                    seen += len(names)
                expected = fixture.GROUP_METHODS if part == "groups" else fixture.ORG_METHODS
                self.assertEqual(methods, expected | (fixture.SHARE_METHODS if shares else set()))
                self.assertEqual((seen, len(methods)), (total, count))
        with self.assertRaises(ValueError):
            fixture.profiles("organizations", self.rid, True)

    def test_follow_runtime_ids_instead_of_sqlite_constants(self):
        spec = fixture.profiles("groups", self.rid, False)["lifecycle"]
        for base in (4, 5):
            symbols, resolved = spec["symbols"].copy(), {}
            self.assertTrue(set(fixture.CREATED.values()).isdisjoint(symbols))
            for phase in fixture.PHASES:
                for batch in fixture.split(spec.get(phase, [])):
                    steps = fixture.cc.substitute(batch, symbols)
                    resolved.update((s["name"], s["request"]) for s in steps)
                    if "capture" in steps[-1]:
                        key = steps[-1]["capture"]
                        symbols[key] = base + list(fixture.CREATED.values()).index(key)
            self.assertEqual(resolved["create-child"][-1], base)
            self.assertEqual(resolved["remove-child"][1], base + 1)
            self.assertEqual(resolved["system-group-has-no-member"][1], base + 2)
            self.assertEqual(resolved["removed-parent-after-c"][1], base)

    def test_original_as_candidate_fails_before_first_rpc(self):
        seed = {"backend": "sqlite", "config": "cfg", "image": "image", "sha256": "c" * 64,
                "container": "one", "pid": 7}

        def original(root, db):
            return nullcontext(SimpleNamespace(evidence=seed))

        api = SimpleNamespace(CServer=original, storage_manifest=lambda root: {})
        spec = {"steps": [{"name": "unused", "request": ["get_group", 1]}]}
        with TemporaryDirectory() as tmp:
            for factory in (original, lambda root, db: original(root, db)):
                with self.subTest(factory=factory), self.assertRaisesRegex(ValueError, "服务端身份"):
                    fixture.run_profile(api, Path(tmp), None, None, seed, factory, "read-only", spec)

    def test_only_new_group_and_organization_times_are_normalized(self):
        clock = {"start": 100}
        rows = [{"group-name": "existing", "id": 3, "timestamp": 40},
                {"group-name": "new", "id": 4, "timestamp": 200},
                {"org-name": "org", "org-id": 3, "ctime": 201}]
        body = {"ret": rows}
        typed = copy.deepcopy(body)
        text = probe.normalize(json.dumps(body), body, typed, clock)
        self.assertEqual(typed, json.loads(text))
        self.assertEqual((typed["ret"][0]["timestamp"], typed["ret"][1]["timestamp"],
                          typed["ret"][2]["ctime"]), (40, 0, 0))
        self.assertEqual(clock, {"start": 100, "group-4": 200, "org-3": 201})
        self.assertEqual(probe.normalize(json.dumps(body), body, copy.deepcopy(body), clock), text)
        for bad in (99, 208, "200", 10**22):
            rows[1]["timestamp"] = bad
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                probe.normalize(json.dumps(body), body, copy.deepcopy(body), clock)
        error = {"ret": -1, "err_code": 0, "err_msg": "error"}
        self.assertEqual(probe.normalize("original", error, {"error": "error"}, clock), "original")

    def test_profile_isolation_and_mysql_failure_injection(self):
        selected = fixture.profiles("organizations", self.rid, False)
        for name, trigger in fixture.TRIGGERS.items():
            with self.subTest(profile=name):
                statements, queries = [], []
                db = SimpleNamespace(_admin=statements.append, query=queries.append)
                fixture.seed_profile(None, db, name, selected[name])
                self.assertEqual(statements, [("USE ccnet_db;\n" + trigger).encode()])
                self.assertTrue(all(sql.startswith("USE ccnet_db;INSERT INTO OrgGroup") for sql in queries))
        with self.assertRaises(ValueError):
            fixture.seed_profile(None, None, "", {"seed": [{"sql": "SELECT 1"}]})

    def test_rejects_missing_or_rolled_back_writes_after_injected_failure(self):
        api = SimpleNamespace(digest=lambda rows: rows)
        profile = "organization-group-link-failure"
        good = {"inspect": {"links": [], "groups": [[4, -1]], "paths": [[4, "4"]]}}
        fixture.check_injected_failure(api, profile, [good, good])
        for steps in ([good], [good, {}], [good, {"inspect": {"links": [], "groups": [], "paths": []}}]):
            with self.assertRaises(ValueError):
                fixture.check_injected_failure(api, profile, steps)


if __name__ == "__main__":
    unittest.main()
