"""检查原始请求、配置写入和接管后的边界。"""

from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest

if __package__:
    from . import config_fixture as fixture
else:
    import config_fixture as fixture


class ConfigFixtureTest(unittest.TestCase):
    rid = "bbbbbbbb-aaaa-cccc-dddd-eeeeeeeeeeee"

    def test_frozen_steps_and_backend_sql(self):
        for backend in ("sqlite", "mysql"):
            with self.subTest(backend=backend):
                rounds = fixture.rounds_for(backend, self.rid)
                self.assertEqual(list(map(len, rounds)), [60, 5, 5, 1])
                rows = [s for steps in rounds for s in steps]
                self.assertEqual(len({s["name"] for s in rows}), 71)
                self.assertEqual({s["request"][0] for s in rounds[0] + rounds[1]},
                                 fixture.METHODS | {"get_repo_history_limit"})
                self.assertEqual({s["name"] for s in rows if s.get("raw_only")},
                                 {"null-group", "null-key", "null-set-string", "truncated-utf8-response"})
                self.assertEqual(sum(len(s.get("inspect", {})) for s in rows), 25)
                for step in rows:
                    if step["request"][0].startswith("set_"):
                        self.assertIn("rows", step["inspect"])
                    if step["request"][0] == "get_repo_history_limit":
                        self.assertEqual(step["request"][1], self.rid)
                    if step["name"] == "long-string-stores-first-255-bytes":
                        sql = step["inspect"]["truncation"]["sql"]
                        self.assertIn("AS BINARY)" if backend == "mysql" else "AS BLOB)", sql)
                        self.assertEqual(len(step["request"][-1].encode()), 257)
                        self.assertEqual(step["expect"], -1 if backend == "mysql" else 0)
                    if step["name"] == "truncated-utf8-response":
                        self.assertEqual(step["raw_expect"], {"ret": None} if backend == "mysql" else {})
        with self.assertRaises(ValueError):
            fixture.rounds_for("sqlite", "not-a-repo")

    def test_original_c_cannot_be_passed_as_candidate(self):
        seed = {"backend": "sqlite", "config": "conf", "image": "image", "client": "client", "sha256": "c"}

        def original(root, db, *, config_append):
            return nullcontext(SimpleNamespace(evidence=seed))

        api = SimpleNamespace(CServer=original, storage_manifest=lambda root: {})
        with TemporaryDirectory() as tmp, self.assertRaisesRegex(ValueError, "服务端身份"):
            fixture.run_copy(api, Path(tmp), None, seed, [[]], "conf", original)

    def test_failed_writes_and_handoff_must_be_observable(self):
        api = SimpleNamespace(digest=lambda rows: rows)
        checks = {
            "write-history-override": {"history": [["23", 0]]},
            "write-string-override": {"string": [[" \tSQLite 配置\n ", 0]]},
            "long-string-stores-first-255-bytes": {"truncation": [[255, "78E7"]]},
            "exact-255": {"rows": "before"}, "fail-insert": {"rows": "before"},
            "fail-update": {"rows": "before"}, "restart-dups": {"rows": "before"},
            "C-continues": {"rows": "after"}, "C-restarted": {"rows": "after"},
        }

        def verify(items):
            fixture.check_writes(api, "sqlite", [{"name": k, "inspect": v} for k, v in items.items()])

        verify(checks)
        for step, state in (("fail-insert", "after"), ("fail-update", "after"), ("restart-dups", "after"),
                            ("C-continues", "before"), ("C-restarted", "before")):
            with self.subTest(step=step), self.assertRaises(ValueError):
                verify({**checks, step: {"rows": state}})


if __name__ == "__main__":
    unittest.main()
