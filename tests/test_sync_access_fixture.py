"""同步请求顺序、原始 HTTP 边界、事件和两张令牌表的离线回归。"""

from copy import deepcopy
import json
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import read_rpc_matrix as rpc
    import sync_access_fixture as fixture
    import sync_access_probe as probe

p, rows = fixture.plans, fixture.rows
API = SimpleNamespace(digest=lambda obj: rpc.sha(rpc.canonical(obj)),
                      file_sha256=lambda path: probe.digest(path.read_bytes()))
PLANS = fixture.plan()


def step_named(profile, name):
    return next(s for s in PLANS[profile]["steps"] if s["name"] == name)


def response(body):
    return (f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\nContent-Type: text/plain\r\n"
            "Connection: close\r\n\r\n").encode() + body


class PlanTests(unittest.TestCase):
    def test_every_frozen_request_and_expected_projection_is_preserved(self):
        count = 0
        lengths = {}
        for file, (names, requests, expected) in p.FILES.items():
            original = p.cc.frozen(f"v7/{file}.json", requests)["profiles"]
            history = p.cc.frozen(f"v7/{file}.expected.json", expected)
            for name in names:
                spec = PLANS[name]
                lengths[name] = []
                for phase in p.PHASES:
                    steps = spec[phase]
                    frozen = [step for step in steps if "history" in step]
                    count += len(frozen)
                    self.assertEqual([step["history"] for step in frozen], history[name].get(phase, []))
                    self.assertEqual([{k: v for k, v in step.items() if k != "history"} for step in frozen],
                                     original[name].get(phase, []))
                    lengths[name].append(len(steps))
                    self.assertEqual([s["rpc"][1] for s in steps[-2:]], ["seaf_server.event", "seaf_server.stats"])
                    for batch in fixture.batches(steps):
                        for index, step in enumerate(batch):
                            if p.PERM in step.get("http", {}).get("path", ""):
                                self.assertEqual(batch[index + 1]["rpc"], ["pop_event", "seaf_server.event"])
                                if "client_id" in step["http"].get("query", {}):
                                    self.assertEqual(index + 2, len(batch))
                            if "rpc" in step and step["rpc"][0] != "pop_event":
                                self.assertEqual(index + 1, len(batch))
        self.assertEqual(count, 64)
        self.assertEqual(lengths, {p.BASE: [39, 4, 6], p.AUTH: [46, 4, 4], p.LIVE: [35, 8, 8],
                                   p.CLOUD: [5, 4, 4], p.QUOTA: [21, 6, 3]})

    def test_no_config_overlays(self):
        for backend in ("sqlite", "mysql"):
            normal = fixture.config(backend, p.BASE)
            self.assertEqual(normal, fixture.config(backend, p.AUTH))
            self.assertIn(f"type={backend}\n", normal)
            self.assertTrue(normal.endswith("use_go_fileserver=false\n"))
            self.assertEqual(fixture.config(backend, p.QUOTA), normal + "[quota]\ndefault=1K\n")
            self.assertEqual(fixture.config(backend, p.CLOUD), normal + "\n[general]\ncloud_mode=true\n\n")
        self.assertEqual(fixture.options(p.CLOUD), {"config_append": p.CLOUD_CONFIG})
        self.assertEqual(fixture.options(p.QUOTA), {"web_profile": "sync-quota"})

    def test_trace_requires_actual_wire_and_all_stops(self):
        step = step_named(p.BASE, "missing-head-token")
        spec = {s: [] for s in p.PHASES}
        spec["steps"] = [step]
        case = {"method": "GET", "name": step["name"], "phase": "steps", "frozen": False, "raw": "wire",
                "request": API.digest(step["http"]), "size": 0, "body_sha256": probe.digest(b"")}
        trace = {"cases": [case], "http": {step["name"]: {"wire_sha256": "wire", "normalized_sha256": "wire", "request_sha256": "q"}},
                 "issued": {}, "stopped": dict.fromkeys(p.PHASES), "processes": [{}, {}, {}]}
        fixture.check_trace(API, spec, trace)
        for bad in ({"cases": []}, {"stopped": {}}, {"processes": []},
                    {"cases": [dict(case, raw="other")]}, {"cases": [dict(case, frozen=True)]},
                    {"cases": [dict(case, request="other")]}):
            with self.subTest(change=bad.keys()), self.assertRaises(ValueError):
                fixture.check_trace(API, spec, trace | bad)


class WireTests(unittest.TestCase):
    def test_both_replies_are_significant(self):
        first = b"HTTP/1.1 400 Bad Request\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        double = first + first[:-2] + b"Connection: close\r\n\r\n"
        self.assertEqual(probe.parse(double, True), (400, b""))
        self.assertEqual(probe.parse(first, True), (400, b""))
        self.assertEqual(probe.parse(first, False), (400, b""))
        for raw, expected in ((double, False), (first + first, True),
                              (double + b"x", True), (first + b"x", False)):
            with self.assertRaises(ValueError):
                probe.parse(raw, expected)

    def test_derp_reason_content_type_and_length(self):
        for code in (443, 444, 445):
            wire = f"HTTP/1.1 {code} DERP\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode()
            self.assertEqual(probe.parse(wire, False), (code, b""))
            self.assertEqual(probe.parse(wire.replace(b"DERP", b"<none>"), False), (code, b""))
        wire = response(b"abcd")
        self.assertEqual(probe.parse(wire, False), (200, b"abcd"))
        for other in (wire[:-1], wire + b"x", wire.replace(b"Content-Type: text/plain\r\n", b"")):
            with self.assertRaises(ValueError):
                probe.parse(other, False)

    def test_head_matches_master_and_commit_must_equal_stored_bytes(self):
        rid = PLANS[p.BASE]["symbols"]["repo"]
        oid = "1" * 40
        symbols = {"repo": rid, "head": oid, "sync_token": secrets.token_hex(20)}
        payload = json.dumps({"is_corrupted": 0, "head_commit_id": oid}).encode()
        with patch.object(probe, "fetch", return_value=response(payload)):
            step = step_named(p.BASE, "read-head-with-owner-token")
            case, record, _ = probe.exchange(step, symbols, {rid: oid}, {}, {})
            self.assertTrue(case["historical_match"])
            self.assertEqual(case["raw"], probe.digest(probe.canonical_wire(200, payload)))
            with self.assertRaises(ValueError):
                probe.exchange(step, symbols, {rid: "2" * 40}, {}, {})
        body = json.dumps({"repo_id": rid, "commit_id": oid}).encode()
        with TemporaryDirectory() as tmp, patch.dict(probe.os.environ, {"SEAFILE_DATA_DIR": tmp}):
            obj = Path(tmp) / "storage/commits" / rid / oid[:2] / oid[2:]
            obj.parent.mkdir(parents=True)
            obj.write_bytes(body)
            step = step_named(p.BASE, "read-commit-object")
            with patch.object(probe, "fetch", return_value=response(body)):
                case, _, _ = probe.exchange(step, symbols, {}, {}, {})
                self.assertEqual(case["commit"], oid)
                self.assertFalse(case["historical_match"])
                obj.write_bytes(body + b"\n")
                with self.assertRaises(ValueError):
                    probe.exchange(step, symbols, {}, {}, {})

    def test_issuance_masks_dynamic_value_without_hiding_json_spacing(self):
        step = step_named(p.BASE, "issue-owner-sync-token")
        token = secrets.token_hex(20)
        alias, key = step["capture"], secrets.token_hex(40)
        raw = {"ret": token}
        seen = []
        for text in (json.dumps(raw), rpc.canonical(raw)):
            output = {"issued": {}, "relay": {}}
            with patch.object(probe, "call", return_value=(text, raw, raw)):
                case = probe.observe(None, step, PLANS[p.BASE]["symbols"].copy(), output, {alias: key}, None)
            self.assertNotIn(token, rpc.canonical([case, output]))
            restored = probe.mask(bytes.fromhex(output["relay"][alias]), key).decode()
            self.assertEqual(rpc.sha(restored), output["issued"][alias])
            self.assertTrue(case["historical_match"])
            seen.append(case)
        self.assertNotEqual(seen[0]["raw"], seen[1]["raw"])
        self.assertEqual(seen[0]["decoded"], seen[1]["decoded"])

    def test_update_waits_for_both_clocks_to_pass_registration(self):
        samples = [[120, 120_000_000_000], [120, 121_000_000_000],
                   [121, 120_999_999_999], [121, 121_000_000_000]]
        with patch.object(probe, "clocks", side_effect=samples) as clocks:
            probe.wait_past_registration(120)
        self.assertEqual(clocks.call_count, len(samples))

    def test_event_uses_origin_and_actual_terminal_name(self):
        step = step_named(p.LIVE, "virtual-readonly-allows-download")
        symbols = dict(PLANS[p.LIVE]["symbols"], virtual_token=secrets.token_hex(20))
        view = [symbols["origin"], "/docs/near/deep"]
        empty = b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        with patch.object(probe, "fetch", return_value=empty):
            _, _, event = probe.exchange(step, symbols, {}, {symbols["nested"]: view},
                                         {"virtual_token": symbols["owner"]})
        self.assertEqual([event["repo_id"], event["file_path"]], view)
        self.assertEqual(event["user_agent"], "")
        self.assertEqual(event["msg_type"], "repo-download-sync")


class StateTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        fixture.data.restore_files(self.root, "granted")
        self.state = rows.State(API, self.root, None, PLANS[p.BASE]["symbols"])

    def test_peer_null_is_not_an_empty_token_and_normalization_keeps_ownership(self):
        alias, token = "issued", secrets.token_hex(20)
        data = {rows.USERS: [[1, token, "repo", "user"]], rows.PEERS: [[1, None]]}
        issued = {alias: rpc.sha(token)}
        result = rows.normalize(rows.fingerprint_rows(deepcopy(data)), issued)
        self.assertEqual(result, {rows.USERS: [[1, alias, "repo", "user"]], rows.PEERS: [[1, None]]})
        for table, value in ((rows.PEERS, ""), (rows.USERS, None), (rows.USERS, secrets.token_hex(20))):
            other = deepcopy(data)
            other[table][0][1] = value
            with self.assertRaises(ValueError):
                rows.normalize(rows.fingerprint_rows(other), issued)

    def test_authorization_device_requires_real_row_and_timestamp(self):
        step = step_named(p.BASE, "authorization-device")
        record = {step["name"]: {"window": [120, 121]}}
        peer = [1, None, "g" * 40, "127.0.0.1", "desk", 120, "9.0.0"]
        for wrong in ([], [peer[:5] + [119, peer[-1]]], [[1, "", *peer[2:]]]):
            observed = dict(self.state.rows, **{rows.PEERS: wrong})
            with self.assertRaises(ValueError):
                self.state.check(API, [step], [{}], observed, record)
        observed = dict(self.state.rows, **{rows.PEERS: [peer]})
        self.state.check(API, [step], [{}], observed, record)
        self.assertEqual(record[step["name"]]["sync_time"], 120)
        self.assertEqual(rows.stable(observed)[rows.PEERS][0][5], 0)
        self.assertEqual(observed[rows.PEERS][0][5], 120)

    def test_update_cannot_reuse_initial_sync_time_even_within_the_window(self):
        step = step_named(p.BASE, "update-device")
        peer = [1, "sync_token", "c" * 40, "127.0.0.1", "桌面+端", 120, "9.0.1"]
        self.state.rows[rows.PEERS] = [peer]
        updated = [*peer[:3], "192.0.2.19", peer[4], 120, "9.0.2"]
        record = {"update-device": {"window": [120, 121]}}
        observed = dict(self.state.rows, **{rows.PEERS: [updated]})
        with self.assertRaisesRegex(ValueError, "时间未更新"):
            self.state.check(API, [step], [{}], observed, record)
        record["update-device"]["window"] = [121, 121]
        with self.assertRaises(ValueError):
            self.state.check(API, [step], [{}], observed, record)
        updated[5] = 121
        self.state.check(API, [step], [{}], observed, record)
        self.assertEqual(peer[5], 121)

    def test_stopped_export_rejects_changed_storage_and_unrelated_database(self):
        storage = fixture.data.storage(API, self.root)
        self.state.export(API, self.root, None, {}, storage)
        with self.assertRaises(ValueError):
            self.state.export(API, self.root, None, {}, {**storage, "sha256": ""})
        fixture.cc.seed_rows(self.root, None, {"seed": [{"sql": "UPDATE RepoInfo SET status=1", "params": []}]})
        with self.assertRaisesRegex(ValueError, "停服后"):
            self.state.export(API, self.root, None, {}, storage)


if __name__ == "__main__":
    unittest.main()
