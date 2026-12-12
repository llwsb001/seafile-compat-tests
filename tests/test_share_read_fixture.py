"""分享列表的冻结边界、单次调用、持久化和进程隔离。"""

from contextlib import closing, nullcontext
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import read_rpc_matrix, share_read_fixture as fixture
    with patch.dict(sys.modules, read_rpc_matrix=read_rpc_matrix):
        from . import ccnet_probe
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe):
            from . import share_read_probe as probe
else:
    import share_read_fixture as fixture
    import share_read_probe as probe


class ShareReadFixtureTest(unittest.TestCase):
    def test_frozen_steps_keep_order_and_only_sqlite_uses_frozen_responses(self):
        for backend in ("sqlite", "mysql"):
            selected = fixture.profiles(backend)
            for suite, (digest, _, expected) in fixture.V5.items():
                original = fixture.cc.frozen(f"v5/{suite}.json", digest)["profiles"]
                count = 0
                for name, spec in original.items():
                    for phase in fixture.PHASES[:3]:
                        steps = spec.get(phase, [])
                        count += len(steps)
                        actual = selected[name][phase][:len(steps)]
                        self.assertEqual([(s["name"], s["request"]) for s in actual],
                                         [(s["name"], fixture.cc.substitute(s["request"], spec["symbols"]))
                                          for s in steps])
                        self.assertTrue(all(("python" in s) == (backend == "sqlite") for s in actual))
                self.assertEqual(count, expected)
            self.assertNotIn("go_expected", json.dumps(selected))
            self.assertNotIn("share_writes", json.dumps(selected))
            self.assertNotIn("management", {k for spec in selected.values() for k in spec})
        with self.assertRaisesRegex(ValueError, "后端"):
            fixture.profiles("other")
        with self.assertRaisesRegex(ValueError, "版本"):
            fixture.run(SimpleNamespace(REVISION="unknown"), "sqlite")

    def test_handoff_and_inspection_boundaries(self):
        sizes = {"personal": [22, 2, 3, 1], "group": [26, 2, 3, 1], "public": [21, 1, 2, 1],
                 "default-read-only": [32, 0, 0, 0], "two-organizations": [45, 1, 1, 0],
                 "organization-link-changes": [5, 1, 2, 1]}
        selected = fixture.profiles("mysql")
        self.assertEqual(set(selected), set(sizes))
        calls = []
        for name, spec in selected.items():
            phases = [spec.get(phase, []) for phase in fixture.PHASES]
            self.assertEqual(list(map(len, phases)), sizes[name])
            names = [s["name"] for phase in phases for s in phase]
            self.assertEqual(len(names), len(set(names)))
            if phases[-1]:
                self.assertTrue(phases[-2][-1]["name"].startswith("c-continues-"))
                self.assertTrue(phases[-1][0]["name"].startswith("c-verified-"))
            for phase in phases:
                batches = list(fixture.cc.batches(phase))
                self.assertEqual([s for batch, _ in batches for s in batch], phase)
                for batch, queries in batches:
                    self.assertTrue(all("inspect" not in s for s in batch[:-1]))
                    self.assertEqual(set(queries), set(batch[-1].get("rows", {})))
                    self.assertTrue(all("rowid" not in q["sql"] for q in queries.values()))
                calls.extend(phase)
        self.assertEqual(len(calls), 173)
        self.assertEqual(sum(s.get("missing", False) for s in calls), 8)
        self.assertEqual([s["request"][0] for s in calls if s.get("raw_only")], ["set_org_group_repo_permission"])
        self.assertEqual(sum("changed" in s.get("inspect", {}) for s in calls), 23)
        self.assertEqual(sum(len(s.get("inspect", {})) for s in calls), 27)

    def test_seed_is_backend_specific_and_preserves_org_rows(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture.data.restore_files(root, "granted")
            spec = fixture.profiles("sqlite")["two-organizations"]
            fixture.cc.seed_rows(root, None, spec)
            check = next(s for s in spec["steps"] if "inspect" in s)
            for key, query in check["inspect"].items():
                db = root / fixture.data.PATHS[query.get("database", "seafile.db")]
                with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as conn:
                    self.assertEqual([list(row) for row in conn.execute(query["sql"])], check["rows"][key])
        statements = []
        fixture.cc.seed_rows(None, SimpleNamespace(query=statements.append), spec)
        self.assertEqual(len(statements), 7)
        self.assertTrue(all("example.test" not in sql and "?" not in sql for sql in statements))
        self.assertTrue(all(sql.startswith("USE ccnet_db;") for sql in statements[:4]))
        self.assertIn("INSERT INTO OrgSharedRepo (org_id,repo_id,from_email,to_email,permission)", statements[5])

    def test_candidate_and_network_identity_must_match_before_rpc(self):
        common = {"backend": "sqlite", "container": "one", "client": fixture.CLIENT, "pid": 7,
                  "image": "locked", "config": "use_go_fileserver=false", "socket": "/tmp/seaf/seafile-data/seafile.sock"}
        c = dict(common, binary="/opt/c/bin/seaf-server", revision=fixture.REVISION, sha256="c")
        rust = dict(common, binary="/tmp/seaf/seaf-server", client_revision=fixture.REVISION, sha256="rust")
        programs = {}

        def check(ev, original=False, network="none"):
            api = SimpleNamespace(docker=lambda *args: network)
            server = SimpleNamespace(evidence=ev, container_id="one")
            return fixture.identify(api, server, "sqlite", None, original, programs)

        self.assertEqual(check(c, True)["sha256"], "c")
        self.assertEqual(check(rust)["sha256"], "rust")
        for wrong in (c, dict(rust, sha256="c"), dict(rust, client="other"), dict(rust, image="other"),
                      dict(rust, backend="mysql"), dict(rust, sha256="changed"), dict(rust, socket="/tmp/socket")):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                check(wrong)
        with self.assertRaisesRegex(ValueError, "网络"):
            check(rust, network="host")

    def test_handoff_uses_latest_export_and_rejects_unexpected_changes(self):
        spec = fixture.profiles("sqlite")["personal"]
        events = []

        def server(role, root, db, *, config_append):
            before = (root / "state").read_text()
            events.append((role, before, config_append))
            return nullcontext(SimpleNamespace(stop_and_export=lambda dest: (dest / "state").write_text(next(states))))

        def candidate(root, db, **kwargs):
            return server("rust", root, db, **kwargs)

        api = SimpleNamespace(CServer=lambda root, db, **kwargs: server("c", root, db, **kwargs),
                              digest=lambda values: values)
        with TemporaryDirectory() as tmp, patch.object(fixture.data, "storage", return_value={}), \
                patch.object(fixture, "identify", return_value={}), patch.object(fixture, "execute", return_value=[]), \
                patch.object(fixture, "database", side_effect=lambda api, root, db: (root / "state").read_text()):
            root = Path(tmp)
            (root / "state").write_text("seed")
            states = iter(["written", "written", "continued", "continued"])
            fixture.run_profile(api, "sqlite", root, None, spec, candidate, {})
            self.assertEqual(events, [("rust", "seed", ""), ("rust", "written", ""),
                                      ("c", "written", ""), ("c", "continued", "")])
            states = iter(["written", "lost"])
            with self.assertRaisesRegex(ValueError, "after_restart"):
                fixture.run_profile(api, "sqlite", root, None, spec, candidate, {})

    def test_one_call_even_for_writes_and_unregistered_methods(self):
        class Client:
            calls, peer = 0, 7

            def call_remote_func_sync(self, text):
                self.calls += 1
                self.request = json.loads(text)
                method = self.request[0]
                raw = {"ret": 0} if method == "seafile_add_share" else {
                    "err_code": 500, "err_msg": f"cannot find function {method}."}
                self.response = json.dumps(raw)
                return self.response

            def __getattr__(self, method):
                def invoke(*args):
                    raw = json.loads(self.call_remote_func_sync(json.dumps([method, *args])))
                    if "err_code" in raw:
                        raise RuntimeError(raw["err_msg"])
                    return raw["ret"]
                return invoke

        client = Client()
        payload = {"pid": 7, "steps": [
            {"name": "write", "request": ["seafile_add_share", "repo", "a", "b", "r"], "expect": {"ret": 0}},
            {"name": "raw", "request": ["set_org_group_repo_permission"], "missing": True, "raw_only": True},
            {"name": "typed", "request": ["get_org_group_repoids"], "missing": True},
        ]}
        modules = {"pysearpc": SimpleNamespace(SearpcError=RuntimeError),
                   "pysearpc.client": SimpleNamespace(SearpcObjEncoder=json.JSONEncoder)}
        with patch.dict(sys.modules, modules), patch.object(probe, "client_for", return_value=client):
            calls = probe.run(payload)["cases"]
            self.assertEqual(client.calls, 3)
            self.assertEqual([s["error"] for s in calls], [None, 500, 500])
            self.assertEqual([s["name"] for s in calls if s["decoded"] is None], ["raw"])
            with self.assertRaisesRegex(ValueError, "调用次数"):
                probe.run(payload)
            with self.assertRaisesRegex(ValueError, "未注册"):
                probe.run({"pid": 7, "steps": [dict(payload["steps"][0], missing=True)]})


if __name__ == "__main__":
    unittest.main()
