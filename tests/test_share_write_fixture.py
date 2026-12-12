"""检查冻结输入、单次调用、持锁失败、分享观测、重启与原版接管的约束。"""

from contextlib import closing
from copy import deepcopy
import hashlib
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import read_rpc_matrix as rpc, share_write_fixture as fixture
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe):
            from . import share_write_probe as probe
else:
    import read_rpc_matrix as rpc
    import share_write_fixture as fixture
    import share_write_probe as probe

API = SimpleNamespace(digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())


class ShareWriteTest(unittest.TestCase):
    def test_complete_frozen_inputs_and_supplements(self):
        original = fixture.cc.frozen("v3/manifest.json", fixture.V3)
        plans = fixture.profiles()
        self.assertEqual(set(plans), set(fixture.TARGET))
        methods = set()
        for name, plan in plans.items():
            with self.subTest(name=name):
                steps = plan["steps"]
                if name in original["scenarios"]:
                    source = fixture.cc.substitute(original["scenarios"][name], original["symbols"])
                    self.assertEqual(source["steps"], [s for s in steps if not s["name"].startswith("bulk-")])
                    self.assertEqual(source["handoff"], plan["handoff"])
                    self.assertEqual(source["watch"], plan["watch"])
                self.assertEqual(len(steps), len({step["name"] for step in steps}))
                methods.update(item["request"][0] for item in steps)
                self.assertEqual([r[2] for r in plan["reads"][3:5]], [0, 1])
                self.assertEqual([r[0] for r in plan["reads"][:3]], ["check_permission"] * 3)
                self.assertEqual(bool(plan.get("cloud")), name == "public-cloud")
                locked, = [i for i, s in enumerate(steps) if s.get("lock")]
                self.assertEqual(steps[locked]["request"], steps[locked + 1]["request"])
                self.assertTrue(plan["handoff"])
        self.assertEqual(methods, {
            "seafile_add_share", "set_share_permission", "seafile_remove_share",
            "seafile_group_share_repo", "set_group_repo_permission", "seafile_group_unshare_repo",
            "seafile_remove_repo_group", "set_inner_pub_repo", "unset_inner_pub_repo",
            "seafile_repo_set_access_property",
        })
        self.assertEqual(plans["access"]["reads"][-1][0], "seafile_repo_query_access_property")
        self.assertEqual(sum(len(p["steps"]) + len(p["handoff"]) for p in plans.values()), 82)
        with patch.object(fixture, "V3", "0" * 64), self.assertRaisesRegex(ValueError, "冻结"):
            fixture.profiles()

    def test_even_missing_arguments_are_sent_once(self):
        request = fixture.profiles()["personal"]["steps"][0]["request"]
        client = SimpleNamespace(calls=0, peer=25)

        def single(client, actual):
            self.assertEqual(request, actual)
            client.calls += 1
            raw = {"ret": -1, "err_code": 503, "err_msg": "missing"}
            return rpc.canonical(raw), raw, {"error": "missing"}

        with patch.object(probe, "client_for", return_value=client), patch.object(probe.cc, "call", side_effect=single):
            result = probe.run({"pid": 25, "requests": [request]})
            self.assertEqual(client.calls, 1)
            self.assertEqual(result["calls"][0]["decoded"], API.digest({"error": "missing"}))
            for pid, start in ((24, 0), (25, 1)):
                client.calls = start
                with self.assertRaisesRegex(ValueError, "连接或调用次数"):
                    probe.run({"pid": pid, "requests": [request]})

    def test_sqlite_lock_blocks_real_write_and_is_released_after_failure(self):
        with TemporaryDirectory() as tmp, patch.dict(os.environ, SEAFILE_DATA_DIR=tmp):
            with closing(sqlite3.connect(Path(tmp) / "seafile.db", timeout=0)) as conn:
                conn.execute("CREATE TABLE test (id INTEGER)")
                with self.assertRaisesRegex(RuntimeError, "断开"):
                    with probe.sqlite_lock():
                        with self.assertRaisesRegex(sqlite3.OperationalError, "locked"):
                            conn.execute("INSERT INTO test VALUES (1)")
                        self.assertEqual(conn.execute("SELECT COUNT(*) FROM test").fetchone(), (0,))
                        raise RuntimeError("断开")
                conn.execute("INSERT INTO test VALUES (1)")
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM test").fetchone(), (1,))
        with self.assertRaisesRegex(ValueError, "持锁表"), fixture.mysql_lock(None, "Repo"):
            self.fail("不能锁住分享表之外的表")

    def test_stopped_snapshot_separates_shares_from_other_business_rows(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture.data.restore_files(root, "granted")
            plan = fixture.profiles()["public"]
            checks = fixture.queries(plan, False)
            initial = fixture.stopped_state(API, root, None, checks)
            with closing(sqlite3.connect(root / fixture.data.PATHS["seafile.db"])) as conn:
                conn.execute("INSERT INTO InnerPubRepo VALUES (?,NULL)", (plan["repo"],))
                conn.commit()
                changed = fixture.stopped_state(API, root, None, checks)
                self.assertEqual(initial[1:], changed[1:])
                self.assertEqual(changed[0]["target"], API.digest([[plan["repo"], None]]))
                self.assertNotEqual(initial[0]["InnerPubRepo"], changed[0]["InnerPubRepo"])
                conn.execute("UPDATE RepoOwner SET owner_id='unrelated' WHERE repo_id=?", (plan["repo"],))
                conn.commit()
                self.assertNotEqual(fixture.stopped_state(API, root, None, checks)[1], changed[1])

    def test_reject_missing_sql_wrong_request_and_duplicate_request(self):
        server = Mock(evidence={"pid": 25})
        request = ["unset_inner_pub_repo", "fixture"]
        call = {"request": API.digest(request)}
        for calls, inspect in (([], {"rows": "ok"}), ([call, call], {"rows": "ok"}),
                               ([{"request": "other"}], {"rows": "ok"}), ([call], {})):
            server.run.return_value = {"calls": calls, "inspect": inspect}
            with self.assertRaises(ValueError):
                fixture.probe(API, server, [request], {"rows": "query"})

    def test_mysql_preserves_sql_null_and_primary_keys(self):
        db = Mock()
        plan = fixture.profiles()["public"]
        row = [plan["repo"], None]
        db.query.return_value = ("InnerPubRepo\t" + rpc.canonical([3, *row]).encode().hex()
                                 + "\ntarget\t" + rpc.canonical(row).encode().hex())
        result = fixture.inspect_mysql(API, db, fixture.queries(plan, True))
        self.assertEqual(result["target"], API.digest([row]))
        self.assertEqual(result["InnerPubRepo"], API.digest([[3, *row]]))
        self.assertEqual(result["SharedRepo"], API.digest([]))
        self.assertNotIn(plan["repo"], db.query.call_args.args[0])
        self.assertIn("ORDER BY id", db.query.call_args.args[0])

    def test_changed_state_cannot_pass_restart_failure_or_handoff(self):
        plan = fixture.profiles()["group"]
        rows = {table: "original" for table in fixture.TABLES}
        rows["target"] = API.digest([])
        before = {"inspect": rows, "reads": [{"ret": x} for x in (None, None, None, 0, 0)]}
        for label in ("restart", "takeover", "verify", "group-locked-add"):
            case = deepcopy(before)
            case["name"] = label
            if label == "group-locked-add":
                case.update(method="seafile_group_share_repo", ret=-1)
            fixture.check_step(API, plan, before, case)
            case["inspect"]["RepoGroup"] = "different"
            with self.assertRaisesRegex(ValueError, "改变|变化"):
                fixture.check_step(API, plan, before, case)
        case = {**deepcopy(before), "method": "set_group_repo_permission", "ret": 0, "error": None,
                "name": "C-updates-existing-group-share"}
        with self.assertRaisesRegex(ValueError, "接管"):
            fixture.check_step(API, plan, before, case)
        case["inspect"].update(RepoGroup="changed", target="present")
        with self.assertRaisesRegex(ValueError, "repo_has_been_shared"):
            fixture.check_step(API, plan, before, case)
        case["reads"][-1]["ret"] = 1
        fixture.check_step(API, plan, before, case)
        case["inspect"]["WebAP"] = "unexpected"
        with self.assertRaisesRegex(ValueError, "其它分享表"):
            fixture.check_step(API, plan, before, case)

    def test_reject_wrong_revision_cloud_and_candidate_identity(self):
        seed = {"backend": "sqlite", "config": "use_go_fileserver=false\n", "revision": fixture.REVISION,
                "client": rpc.CLIENT, "sha256": "c", "image": "image"}
        fixture.check_identity(seed, "sqlite", "", seed, True)
        fixture.check_identity({**seed, "sha256": "rust"}, "sqlite", "", seed, False)
        with self.assertRaisesRegex(ValueError, "身份"):
            fixture.check_identity(seed, "sqlite", "", seed, False)
        with self.assertRaisesRegex(ValueError, "云模式"):
            fixture.check_identity(seed, "sqlite", fixture.CLOUD, seed, True)
        with self.assertRaisesRegex(ValueError, "提交"):
            fixture.run(SimpleNamespace(REVISION="other"), "sqlite")
        with self.assertRaisesRegex(ValueError, "后端"):
            fixture.run(SimpleNamespace(REVISION=fixture.REVISION), "other")


if __name__ == "__main__":
    unittest.main()
