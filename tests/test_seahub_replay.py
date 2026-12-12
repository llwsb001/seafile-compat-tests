"""核对真实 Seahub 宿主入口的进程归属、隔离副本与可报告范围。"""

from contextlib import nullcontext, redirect_stdout
import io
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import seahub_fixture as fixture, seahub_probe as probe
else:
    import seahub_fixture as fixture
    import seahub_probe as probe


def report(snapshot="granted"):
    allowed = 9 if snapshot == "granted" else 6
    return {
        "pid": 2, "peer_pid": 2, "hub_pid": 5, "redis_pid": 4, "snapshot": snapshot,
        "client": probe.CLIENT, "python": "3.12.12", "backend": "sqlite",
        "counts": {"account": 4, "login": 4, "directory": 12, "denied": 12 - allowed, "allowed": allowed},
        "cases": probe.expected_cases(snapshot),
        "effects": {"accounts": 4, "credentials": 4},
    }


class SeahubReplayTest(unittest.TestCase):
    def test_requires_live_process_and_both_positive_and_negative_results(self):
        for snapshot in fixture.SNAPSHOTS:
            payload = {"pid": 2, "backend": "sqlite", "snapshot": snapshot}
            expected = probe.expected_cases(snapshot)
            fixture.verify(payload, report(snapshot), expected)
            for change in ({"peer_pid": 9}, {"hub_pid": 4}, {"backend": "mysql"}, {"client": "other"},
                           {"python": "3.10.1"}, {"counts": {}}, {"cases": expected[:-1]}, {"effects": {}}):
                with self.subTest(snapshot=snapshot, change=next(iter(change))), self.assertRaises(ValueError):
                    fixture.verify(payload, {**report(snapshot), **change}, expected)

    def test_checks_image_matches_local_base_and_both_locks(self):
        scope = runpy.run_path(str(fixture.RUNTIME / "build_seahub.py"))
        labels = {"org.seafile.test." + key: value for key, value in (
            ("base", "base"), ("seahub", fixture.build.HUB), ("requirements", fixture.build.LOCK)
        )}

        def check(current):
            with patch.dict(scope["checked_image"].__globals__, {
                "inspect": Mock(side_effect=[("base", {}), ("runtime", current)])
            }):
                return scope["checked_image"]()

        self.assertEqual(check(labels), "runtime")
        for key in labels:
            with self.subTest(key=key), self.assertRaises(ValueError):
                check({**labels, key: "changed"})

    def test_rejects_storage_and_business_db_side_effects(self):
        server = Mock(evidence={"image": "test-image"})
        server.run.return_value = report()
        api = Mock()
        api.CServer.return_value = nullcontext(server)
        for storage, tables in ((["before", "after"], ["db"]), (["same", "same"], ["old", "new"])):
            with patch.object(fixture.share, "identify", return_value={"pid": 2}), \
                    patch.object(fixture.cc, "connect"), \
                    patch.object(fixture.data, "storage", side_effect=storage), \
                    patch.object(fixture.data, "database", side_effect=tables), self.assertRaises(ValueError):
                fixture.run_copy(api, "sqlite", Path("."), None, "granted", None, {},
                                 "test-image", probe.expected_cases("granted"))
        self.assertEqual(server.stop_and_export.call_count, 2)

    def test_no_combined_report_after_a_failure_or_replaced_candidate(self):
        out = io.StringIO()
        api = SimpleNamespace(canonical=json.dumps, file_sha256=lambda _: "binary")
        result = {"programs": {"candidate": "wrong"}}
        with patch.object(fixture.build, "checked_image", return_value="image"), \
                patch.object(fixture, "baseline", return_value=nullcontext((api, Path("mysql")))), \
                patch.object(fixture, "run", side_effect=[result, ValueError("mysql"), result, {}]), \
                redirect_stdout(out):
            with self.assertRaisesRegex(ValueError, "mysql"):
                fixture.main(["--server-repo", "."])
            with self.assertRaisesRegex(ValueError, "产物"):
                fixture.main(["--server-repo", ".", "--candidate", "test", "--backend", "sqlite"])
            self.assertEqual(out.getvalue(), "")
            fixture.main(["--server-repo", ".", "--backend", "mysql"])
        observed = json.loads(out.getvalue())
        self.assertFalse(observed["both_backends"])
        self.assertEqual(observed["results"], {"mysql": {}})


if __name__ == "__main__":
    unittest.main()
