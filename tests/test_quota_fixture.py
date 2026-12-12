"""配额回放的冻结输入、单次调用、写入观测与原版接管。"""

from contextlib import closing, nullcontext
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import quota_fixture as fixture, read_rpc_matrix as rpc
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe):
            from . import quota_probe as probe
else:
    import quota_fixture as fixture
    import quota_probe as probe
    import read_rpc_matrix as rpc

API = SimpleNamespace(digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())


class QuotaTest(unittest.TestCase):
    def test_frozen_phases_and_configuration(self):
        original = fixture.cc.frozen("v5/quota.json", fixture.V5)["profiles"]
        for backend in ("sqlite", "mysql"):
            plans = fixture.profiles(backend)
            self.assertEqual(set(plans), {*original, "special-owner"})
            count = 0
            for name, spec in original.items():
                plan = plans[name]
                self.assertNotIn("management", plan)
                self.assertEqual(plan.get("config_append"), spec.get("config_append"))
                for phase in fixture.PHASES[:3]:
                    steps = fixture.cc.substitute(spec.get(phase, []), spec["symbols"])
                    self.assertEqual(steps, plan[phase][:len(steps)])
                    count += len(steps)
            self.assertEqual(count, 47)
        with patch.object(fixture, "V5", "0" * 64), self.assertRaisesRegex(ValueError, "冻结"):
            fixture.profiles("sqlite")
        with self.assertRaisesRegex(ValueError, "后端"):
            fixture.profiles("other")
        with self.assertRaisesRegex(ValueError, "提交"):
            fixture.run(SimpleNamespace(REVISION="other"), "sqlite")

    def test_method_and_handoff_coverage(self):
        for backend in ("sqlite", "mysql"):
            steps = []
            for spec in fixture.profiles(backend).values():
                plan = [s for phase in fixture.PHASES for s in spec[phase]]
                self.assertEqual(len(plan), len({s["name"] for s in plan}))
                self.assertEqual(spec["after_restart"][-1]["expect"], spec["after_c_handoff"][-3]["expect"])
                self.assertEqual(spec["after_c_handoff"][-2]["request"][0], "set_user_quota")
                self.assertEqual(spec["verify"][0]["expect"], {"ret": 701})
                steps.extend(plan)
            self.assertEqual({s["request"][0] for s in steps}, {
                "seafile_get_user_quota_usage", "seafile_get_user_share_usage", "set_user_quota",
                "get_user_quota", "check_quota", "list_user_quota_usage", "set_server_config_string",
            })
            self.assertEqual(sum(bool(s.get("raw_only")) for s in steps), 5)
            writes = [s for s in steps if s["request"][0] in fixture.WRITES]
            self.assertEqual((len(steps), len(writes)), (123, 32) if backend == "sqlite" else (119, 31))
            for step in writes:
                tables = fixture.queries(backend == "mysql")
                checks = fixture.checks_for(step, tables)
                self.assertTrue({"UserQuota", "SeafileConf"} <= checks.keys())
                self.assertEqual("target" in checks, step["request"][1] is not None)
                self.assertIn("ORDER BY " + ("id" if backend == "mysql" else "rowid"), checks["UserQuota"]["sql"])

    def test_backend_seeding_preserves_virtual_owner_and_group(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture.data.restore_files(root, "granted")
            spec = fixture.profiles("sqlite")["quota-with-shares"]
            fixture.cc.seed_rows(root, None, spec)
            with closing(sqlite3.connect(root / fixture.data.PATHS["seafile.db"])) as conn:
                result = conn.execute("SELECT size,owner_id FROM RepoSize JOIN RepoOwner USING(repo_id) "
                                      "WHERE repo_id=?", (spec["symbols"]["otherVirtual"],)).fetchone()
                self.assertEqual(result, (700, spec["symbols"]["virtualOwner"]))
            with closing(sqlite3.connect(root / fixture.data.PATHS["groupmgr.db"])) as conn:
                self.assertEqual(conn.execute("SELECT COUNT(*) FROM GroupUser WHERE group_id=3 AND user_name=?",
                                              ("reader@example.test",)).fetchone(), (1,))
        statements = []
        fixture.cc.seed_rows(None, SimpleNamespace(query=statements.append),
                             fixture.profiles("mysql")["quota-with-shares"])
        self.assertIn("INSERT IGNORE INTO RepoSize", statements[0])
        self.assertIn("USE ccnet_db;", statements[-1])
        self.assertTrue(all("?" not in sql for sql in statements))
        self.assertNotIn("virtual-owner@example.test", "".join(statements))

    def test_probe_checks_file_and_decodes_raw_only_once(self):
        class Client:
            calls, peer = 0, 8

            def set_user_quota(self, user, value):
                self.calls += 1
                self.request = ["set_user_quota", user, value]
                self.response = '{"ret":-1,"err_code":503,"err_msg":"Bad arguments"}'
                raise RuntimeError("Bad arguments")

            def list_user_quota_usage(self):
                self.calls += 1
                self.request = ["list_user_quota_usage"]
                self.response = '{"ret":null}'
                return []

        modules = {"pysearpc": SimpleNamespace(SearpcError=RuntimeError),
                   "pysearpc.client": SimpleNamespace(SearpcObjEncoder=json.JSONEncoder)}
        client = Client()
        steps = [{"name": "null", "request": ["set_user_quota", None, 1], "raw_only": True},
                 {"name": "empty", "request": ["list_user_quota_usage"]}]
        config = fixture.expected_config("sqlite", "")
        payload = {"steps": steps, "pid": 8, "config_sha256": rpc.sha(config), "inspect": {}}
        with TemporaryDirectory() as tmp, patch.dict(os.environ, SEAFILE_CENTRAL_CONF_DIR=tmp), \
                patch.dict(sys.modules, modules), patch.object(probe, "client_for", return_value=client):
            path = Path(tmp) / "seafile.conf"
            path.write_text(config.rstrip())
            with self.assertRaisesRegex(ValueError, "实际配置"):
                probe.run(payload)
            self.assertEqual(client.calls, 0)
            path.write_text(config)
            calls = probe.run(payload)["cases"]
            self.assertEqual(client.calls, 2)
            self.assertEqual(calls[0]["decoded"], API.digest({"error": "Bad arguments"}))
            self.assertEqual(calls[1]["raw"], rpc.sha('{"ret":null}'))
            self.assertEqual(calls[1]["decoded"], API.digest({"ret": []}))
            with self.assertRaisesRegex(ValueError, "调用次数"):
                probe.run(payload)
            client.calls = 0
            with self.assertRaisesRegex(ValueError, "进程"):
                probe.run({**payload, "pid": 7})

    def test_refuse_dropped_repeated_or_changed_requests_and_missing_sql(self):
        server = Mock(evidence={"pid": 7})
        step = {"name": "read", "request": ["get_user_quota", "user"]}
        record = {"name": "read", "method": "get_user_quota", "request": API.digest(step["request"])}
        before = dict.fromkeys(fixture.queries(False), "initial")
        with patch.object(fixture.cc, "connect"), patch.object(API, "docker", create=True):
            for cases in ([], [record, record], [{**record, "request": "other"}], [record]):
                server.run.return_value = {"cases": cases, "inspect": {}}
                with self.assertRaisesRegex(ValueError, "请求次数|数据库检查"):
                    fixture.execute(API, server, None, [step], before, "config")

    def test_writes_are_observed_before_next_call(self):
        server = Mock(evidence={"pid": 7})
        user, limit = "user", 9007199254740999
        steps = [{"name": "set", "request": ["set_user_quota", user, limit]},
                 {"name": "get", "request": ["get_user_quota", user]}]
        before = {"UserQuota": "old", "SeafileConf": "initial"}
        after = {**before, "UserQuota": "new"}
        rows = {**after, "target": API.digest([[user, limit]])}
        observed = []

        def run(script, payload):
            step, = payload["steps"]
            if step["name"] == "set":
                self.assertEqual(step["expect"], {"ret": 0})
            observed.append((step["name"], set(payload["inspect"])))
            return {"cases": [{"name": step["name"], "method": step["request"][0],
                               "request": API.digest(step["request"]), "error": None}],
                    "inspect": rows if step["name"] == "set" else {}}

        server.run.side_effect = run
        with patch.object(fixture.cc, "connect"), patch.object(API, "docker", create=True):
            _, final = fixture.execute(API, server, None, steps, before, "config")
        self.assertEqual(final, after)
        self.assertEqual(observed, [("set", {"UserQuota", "SeafileConf", "target"}), ("get", set())])
        for invalid in ({**rows, "SeafileConf": "unexpected"}, {**rows, "target": API.digest([[user, float(limit)]])}):
            with self.assertRaisesRegex(ValueError, "写入"):
                fixture.check_state(API, steps[0], before, {"error": None}, invalid)
        for step, error in ((steps[0], 503), (steps[1], None)):
            with self.assertRaisesRegex(ValueError, "读取或失败"):
                fixture.check_state(API, step, before, {"error": error}, rows)

    def test_stopped_state_tracks_primary_keys_and_unrelated_changes(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture.data.restore_files(root, "granted")
            checks = fixture.queries(False)
            initial = fixture.stopped_state(API, root, None, checks)
            with closing(sqlite3.connect(root / fixture.data.PATHS["seafile.db"])) as conn:
                for expected in (1, 2):
                    conn.execute("REPLACE INTO UserQuota VALUES ('user', 5)")
                    conn.commit()
                    changed = fixture.stopped_state(API, root, None, checks)
                    self.assertEqual(changed[1:], initial[1:])
                    self.assertEqual(changed[0]["UserQuota"], API.digest([[expected, "user", 5]]))
                conn.execute("DELETE FROM RepoOwner")
                conn.commit()
                self.assertNotEqual(fixture.stopped_state(API, root, None, checks)[1], initial[1])

    def test_handoff_uses_latest_export_and_refuses_changed_config_or_state(self):
        spec = fixture.profiles("sqlite")["missing-default-and-share-size"]
        append = spec["config_append"]
        config = fixture.expected_config("sqlite", append)
        events = []

        def server(role, root, db, *, config_append):
            events.append((role, (root / "state").read_text(), config_append))
            return nullcontext(SimpleNamespace(evidence={"config": config},
                                               stop_and_export=lambda dest: (dest / "state").write_text(next(states))))

        def candidate(root, db, **kwargs):
            return server("rust", root, db, **kwargs)

        def snapshot(api, root, db, tables):
            return (root / "state").read_text(), "protected", "storage"

        api = SimpleNamespace(CServer=lambda root, db, **kwargs: server("c", root, db, **kwargs), digest=API.digest)
        with TemporaryDirectory() as tmp, patch.object(fixture, "stopped_state", side_effect=snapshot), \
                patch.object(fixture.data, "database", return_value="input"), patch.object(fixture.share, "identify"), \
                patch.object(fixture, "execute") as execute:
            root = Path(tmp)
            (root / "state").write_text("initial")
            expected = ["written", "written", "continued", "continued"]
            execute.side_effect = [([], value) for value in expected]
            states = iter(expected)
            fixture.run_profile(api, "sqlite", root, None, spec, candidate, {})
            self.assertEqual(events, [("rust", "initial", append), ("rust", "written", append),
                                      ("c", "written", append), ("c", "continued", append)])
            execute.side_effect = [([], value) for value in expected]
            states = iter(["written", "lost"])
            with self.assertRaisesRegex(ValueError, "after_restart"):
                fixture.run_profile(api, "sqlite", root, None, spec, candidate, {})
            config = config.rstrip()
            with self.assertRaisesRegex(ValueError, "启动配置"):
                fixture.run_profile(api, "sqlite", root, None, spec, candidate, {})


if __name__ == "__main__":
    unittest.main()
