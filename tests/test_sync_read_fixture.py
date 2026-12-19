"""核实同一批同步回放的还原输入、进程阶段、签发和 HTTP 原始证据。"""

from copy import deepcopy
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import read_rpc_matrix as rpc
    import sync_read_fixture as fixture

api = SimpleNamespace(digest=lambda data: rpc.sha(rpc.canonical(data)))


class SyncReadFixtureTests(unittest.TestCase):
    def test_checkpoints_do_not_separate_requests_and_their_events(self):
        for profile in fixture.plans.plan().values():
            for phase in fixture.PHASES:
                steps = profile[phase]
                batches = list(fixture.access.batches(steps))
                self.assertEqual([step for batch in batches for step in batch], steps)
                for batch in batches:
                    for i, step in enumerate(batch):
                        if step["name"].endswith(("-stats", "-event")) and "-drain-" not in step["name"]:
                            self.assertGreater(i, 0)
                            self.assertIn("http", batch[i - 1])

    def test_wrong_branch_and_virtual_mapping_fail_before_replay(self):
        spec = fixture.plans.plan()[fixture.plans.TREE]
        with TemporaryDirectory(prefix="sync-read-seed-") as tmp:
            root = Path(tmp)
            fixture.data.restore_files(root, "granted")
            rows, _, _ = fixture.rows.sql.stopped(api, root, None)
            fixture.check_seed(root, rows, spec["symbols"], False)
            for key in ("origin_head", "origin_parent"):
                with self.assertRaises(ValueError):
                    fixture.check_seed(root, rows, spec["symbols"] | {key: "0" * 40}, False)
            fixture.rows.target(rows, "VirtualRepo", spec["symbols"]["virtual"])[3] = "/another"
            with self.assertRaises(ValueError):
                fixture.check_seed(root, rows, spec["symbols"], False)

    def test_normalization_is_confined_to_valid_notifications(self):
        phase = "steps"
        name = "test"
        step = {"name": name, "http": {"method": "GET", "path": "/repo/{origin}/jwt-token"}}
        spec = {p: [] for p in fixture.PHASES}
        spec.update(steps=[step], notification=True)
        case = {"name": name, "method": "GET", "phase": phase, "route": "jwt-token", "status": 200,
                "request": api.digest(step["http"]), "body_sha256": "b" * 64, "raw": "d" * 64, "size": 200,
                "frozen": False, "jwt": {"exp": "<72h>"}}
        record = {"request_sha256": "a" * 64, "normalized_sha256": case["raw"], "wire_sha256": "c" * 64,
                  "window": [20, 21], "jwt_exp": 21 + 72 * 3600}
        state = {"tokens": 0, "peers": 0, "storage_sha256": "f" * 64}
        run = {"cases": [case], "http": {name: record}, "issued": {}, "storage_sha256": state["storage_sha256"],
               "processes": [{}, {}, {}], "stopped": {p: state.copy() for p in fixture.PHASES}}
        fixture.check_trace(api, spec, run)
        for changes in ({"normalized_sha256": "a" * 64}, {"wire_sha256": ""}, {"request_sha256": ""},
                        {"jwt_exp": 72 * 3600 + 22}, {"jwt_exp": 72 * 3600 + 19}):
            with self.assertRaises(ValueError):
                fixture.check_trace(api, spec, run | {"http": {name: record | changes}})
        with self.assertRaises(ValueError):
            fixture.check_trace(api, spec | {"notification": False}, run)
        for phase in fixture.PHASES:
            for changes in ({"tokens": 1}, {"peers": 1}, {"storage_sha256": "a" * 64}):
                bad = deepcopy(run)
                bad["stopped"][phase].update(changes)
                with self.assertRaises(ValueError):
                    fixture.check_trace(api, spec, bad)
        ordinary = dict(case, jwt=None)
        with self.assertRaises(ValueError):
            fixture.check_trace(api, spec, run | {"cases": [dict(ordinary, raw="0" * 64)]})
