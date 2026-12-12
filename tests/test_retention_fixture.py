"""v8 冻结请求、状态传播、保留时间与原版接管的负对照。"""

from collections import Counter
from contextlib import closing
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import read_rpc_matrix as rpc, retention_fixture as fixture
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe):
            from . import first_file_probe
            with patch.dict(sys.modules, first_file_probe=first_file_probe):
                from . import retention_probe as probe
else:
    import read_rpc_matrix as rpc
    import retention_fixture as fixture
    import retention_probe as probe

API = SimpleNamespace(REVISION=fixture.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())
ORIGIN, VIRTUAL = fixture.HEAD_TIME
ROOT, DOCS = fixture.share.ORIGIN, fixture.share.DOCS


def call(item, rows, window=None):
    return {"request": API.digest(item["request"]), "text": json.dumps(item["raw"], separators=(",", ":")),
            "typed": item["python"], "rows": rows, "window": window}


def copy_report(plan, identifier):
    return {
        "mysql_uuid": identifier, "input_sha256": "same",
        "processes": [{"container": identifier + phase} for phase in fixture.PHASES],
        "phases": dict.fromkeys(fixture.PHASES),
        "cases": [{"phase": phase, "name": step["name"], "method": step["request"][0],
                   "request": API.digest(step["request"]), "frozen": step["frozen"], "raw": "same"}
                  for phase in fixture.PHASES for step in plan[phase]],
    }


class ProtocolTest(unittest.TestCase):
    def test_frozen_inputs_and_all_four_phases(self):
        plans = fixture.profiles()
        self.assertEqual({name: [len(p[phase]) for phase in fixture.PHASES] for name, p in plans.items()}, {
            "merge-and-limits": [55, 4, 8, 4], "cleanup-and-handoff": [13, 4, 9, 4],
            "configured-default": [4, 4, 8, 4], "legacy-null-cutoff": [1, 4, 8, 4],
            "sqlite-write-errors": [5, 4, 8, 4],
        })
        calls = [s for p in plans.values() for phase in fixture.PHASES for s in p[phase]]
        self.assertEqual(sum(s["frozen"] for s in calls), 59)
        writes = Counter(s["request"][0] for p in plans.values() for s in p["steps"]
                         if s["request"][0] in fixture.WRITES)
        self.assertEqual(writes, {fixture.LIMIT: 12, fixture.SINCE: 10, fixture.STATUS: 11, fixture.CLEAN: 11})
        for p in plans.values():
            self.assertEqual([s["request"][0] for s in p["after_c_handoff"] if s["request"][0] in fixture.WRITES],
                             [fixture.SINCE, fixture.CLEAN, fixture.LIMIT, fixture.STATUS])
            self.assertEqual(len(p["verify"][-1]["raw"]["ret"]), 1)
        for attr in ("REQUESTS", "EXPECTED"):
            with patch.object(fixture, attr, "bad"), self.assertRaisesRegex(ValueError, "摘要"):
                fixture.profiles()

    def test_request_raw_bytes_and_decoded_empty_list(self):
        item = fixture.profiles()["merge-and-limits"]["steps"][5]
        self.assertEqual((item["raw"], item["python"]), ({"ret": None}, {"ret": []}))
        rows = {"RepoValidSince": []}
        observed = call(item, rows)
        fixture.record(API, item, observed, "steps", rows, {})
        for change in ({"request": "bad"}, {"text": '{"ret": null}'}, {"typed": {"ret": None}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                fixture.record(API, item, {**observed, **change}, "steps", rows, {})

    def test_both_copies_omitting_same_step_or_sharing_instances_must_fail(self):
        plan = fixture.profiles()["cleanup-and-handoff"]
        copies = [copy_report(plan, "one"), copy_report(plan, "two")]
        fixture.compare(API, "mysql", plan, copies)
        for field in ("mysql_uuid", "input_sha256", "processes", "raw"):
            pair = deepcopy(copies)
            if field == "raw":
                pair[1]["cases"][0]["raw"] = "different"
            else:
                pair[1][field] = "different" if field == "input_sha256" else pair[0][field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                fixture.compare(API, "mysql", plan, pair)
        for copy in copies:
            copy["cases"].pop(3)
        with self.assertRaisesRegex(ValueError, "步骤缺失"):
            fixture.compare(API, "mysql", plan, copies)

    def test_candidate_waits_for_all_c_comparisons(self):
        factories = []

        def broken(api, backend, seed, db, plan, factory, programs):
            factories.append(factory)
            out = copy_report(plan, str(len(factories)))
            if len(factories) == 10:
                out["cases"][0]["raw"] = "wrong"
            return out

        with patch.object(fixture, "run_profile", side_effect=broken), self.assertRaisesRegex(ValueError, "raw"):
            fixture.run(API, "sqlite", candidate=object())
        self.assertEqual(factories, [None] * 10)

    def test_probe_rejects_wrong_binary_config_and_client_before_calling(self):
        good = {"pid": 44, "sha256": rpc.sha("actual"), "binary": "/tmp/seaf/seaf-server",
                "config": "test", "client_sha256": rpc.sha("actual")}
        with patch.dict(probe.os.environ, SEAFILE_CENTRAL_CONF_DIR="/tmp/conf"), \
                patch.object(probe.os, "readlink", return_value=good["binary"]), \
                patch.object(Path, "read_bytes", return_value=b"actual"), \
                patch.object(Path, "read_text", return_value="test"), patch.object(probe, "client_for") as client:
            for key in ("binary", "sha256", "config", "client_sha256"):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    probe.run({**good, key: "wrong"})
            client.assert_not_called()


class EffectsTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        fixture.share.data.restore_files(self.root, "granted")
        fixture.install_history(API, self.root)
        self.plan = fixture.profiles()["merge-and-limits"]
        fixture.cc.seed_rows(self.root, None, self.plan)
        self.rows, self.other = fixture.stopped(API, self.root, None)
        self.path = self.root / fixture.share.data.PATHS["seafile.db"]

    def test_archive_and_unrelated_database_digest(self):
        storage = fixture.share.data.storage(API, self.root)
        self.assertEqual(storage["counts"], {"commits": 23, "fs": 7})
        self.assertEqual(storage["sha256"], "9e3e8a5da4dc00787c2afaa59d4531d7c738b72d9048c765d9788d0902a5944a")
        with patch.object(fixture, "ARCHIVE", "wrong"), self.assertRaisesRegex(ValueError, "摘要"):
            fixture.install_history(API, self.root)
        with closing(sqlite3.connect(self.path)) as conn:
            conn.execute("UPDATE RepoOwner SET owner_id='changed' WHERE repo_id=?", (ROOT,))
            conn.commit()
        rows, other = fixture.stopped(API, self.root, None)
        self.assertEqual(rows, self.rows)
        self.assertNotEqual(other, self.other)

    def test_virtual_and_origin_status_propagation_without_new_rows(self):
        item = fixture.step("root", [fixture.STATUS, ROOT, 1])
        rows = fixture.update(self.rows, item, None, None, {})
        changed = [r[1] for r in rows["RepoInfo"] if r[7] == 1]
        self.assertEqual(len(changed), 5)
        self.assertIn(ROOT, changed)
        self.assertIn(DOCS, changed)
        for missing in (ORIGIN, self.plan["symbols"]["absent"]):
            noop = fixture.step("missing", [fixture.STATUS, missing, 1])
            self.assertEqual(fixture.update(rows, noop, None, None, {}), rows)
        virtual = fixture.step("virtual", [fixture.STATUS, DOCS, 0])
        new = fixture.update(rows, virtual, None, None, {})
        self.assertEqual([r[1] for r in new["RepoInfo"] if r[7] == 1], [r for r in changed if r != DOCS])
        for table in ("RepoInfo", "Branch", "VirtualRepo"):
            wrong = deepcopy(rows)
            wrong[table][0][0] += 100
            with self.subTest(table=table), self.assertRaisesRegex(ValueError, "主键"):
                fixture.record(API, item, call(item, wrong), "steps", self.rows, {})

    def test_history_limit_replace_id_virtual_noop_and_duplicate_null_cutoff(self):
        rows = self.rows
        for request in ([fixture.LIMIT, ORIGIN, 0], [fixture.LIMIT, ORIGIN, -9],
                        [fixture.LIMIT, VIRTUAL, 4], [fixture.SINCE, None, 5], [fixture.SINCE, None, 6]):
            rows = fixture.update(rows, fixture.step("check", request), None, None, {})
        self.assertEqual(rows["RepoHistoryLimit"], [[2, ORIGIN, -9]])
        self.assertEqual(rows["RepoValidSince"], [[1, None, 5], [2, None, 6]])
        repeat = fixture.step("duplicate", [fixture.LIMIT, ORIGIN, -9])
        with self.assertRaisesRegex(ValueError, "主键"):
            fixture.record(API, repeat, call(repeat, rows), "steps", rows, {})

    def test_cleanup_uses_call_window_and_preserves_stronger_cutoff(self):
        now = 1800000000
        item = fixture.step("clock", [fixture.CLEAN, ORIGIN, 1])
        stable = set()
        for start in (now, now + 17):
            clocks = {}
            window = [start, start + 1]
            observed = {**self.rows, "RepoValidSince": [[1, ORIGIN, start + 1 - 86400]]}
            case, new = fixture.record(API, item, call(item, observed, window), "steps", self.rows, clocks)
            stable.add(case["rows"])
            self.assertEqual(clocks[1]["window"], window)
            head = fixture.step("head", [fixture.CLEAN, ORIGIN, 0])
            self.assertEqual(fixture.update(new, head, None, None, {}), new)
            new["RepoValidSince"][0][2] -= 1
            with self.assertRaisesRegex(ValueError, "改写"):
                fixture.normalized(API, new, clocks)
        self.assertEqual(len(stable), 1)
        for bad in (now - 86401, now - 86398, now - 86400.0, None):
            observed = {**self.rows, "RepoValidSince": [[1, ORIGIN, bad]]}
            with self.subTest(bad=bad), self.assertRaisesRegex(ValueError, "窗口"):
                fixture.update(self.rows, item, observed, [now, now + 1], {})

    def test_failed_writes_must_preserve_all_rows(self):
        plan = fixture.profiles()["sqlite-write-errors"]
        for item in plan["steps"]:
            if item["request"][0] in fixture.WRITES:
                self.assertEqual(item["raw"]["ret"], -1)
                observed = {**self.rows, "RepoValidSince": [[1, ORIGIN, 15]]}
                with self.subTest(step=item["name"]), self.assertRaisesRegex(ValueError, "数据库"):
                    fixture.record(API, item, call(item, observed), "steps", self.rows, {})

    def test_real_sqlite_trigger_recovery_and_schema(self):
        seed = fixture.profiles()["sqlite-write-errors"]["seed"]
        triggers = [item for item in seed if item["sql"].startswith("CREATE TRIGGER")]
        fixture.faults(self.root, None, triggers)
        rows, other = fixture.stopped(API, self.root, None)
        self.assertEqual(rows, self.rows)
        self.assertNotEqual(other, self.other)
        with closing(sqlite3.connect(self.path)) as conn:
            for sql in ("REPLACE INTO RepoHistoryLimit VALUES (?, 1)",
                        "REPLACE INTO RepoValidSince VALUES (?, 1)",
                        "UPDATE RepoInfo SET status=1 WHERE repo_id=?"):
                with self.assertRaises(sqlite3.IntegrityError):
                    conn.execute(sql, (ROOT,))
        fixture.faults(self.root, None, triggers, remove=True)
        self.assertEqual(fixture.stopped(API, self.root, None), (self.rows, self.other))
        with closing(sqlite3.connect(self.path)) as conn:
            self.assertEqual(conn.execute("UPDATE RepoInfo SET status=1 WHERE repo_id=?", (ROOT,)).rowcount, 1)

    def test_mysql_auto_increment_is_checked_before_normalizing(self):
        def mysql_dump(counter):
            return f"CREATE TABLE `RepoValidSince` (\n) ENGINE=InnoDB AUTO_INCREMENT={counter};".encode()

        rows = {"RepoValidSince": [[3, ORIGIN, 1234]]}
        with patch.object(fixture, "mysql_rows", return_value=rows):
            db = SimpleNamespace(snapshot=lambda: mysql_dump(4))
            self.assertEqual(fixture.stopped(API, self.root, db)[0], rows)
            db.snapshot = lambda: mysql_dump(5)
            with self.assertRaisesRegex(ValueError, "自增计数"):
                fixture.stopped(API, self.root, db)


if __name__ == "__main__":
    unittest.main()
