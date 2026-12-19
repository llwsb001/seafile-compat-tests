"""离线核对同步读取输入、帧和事件，凭据仅在本测试进程内临时生成。"""

import hmac
import json
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import library_keys_fixture as keys
    import read_rpc_matrix as rpc
    import sync_access_rows as rows
    import sync_read_http as http
    import sync_read_plan as p
    import sync_read_probe as probe

PLANS = p.plan()
API = SimpleNamespace(digest=lambda obj: rpc.sha(rpc.canonical(obj)),
                      file_sha256=lambda path: http.digest(path.read_bytes()))


def step(profile, name):
    return next(item for item in PLANS[profile]["steps"] if item["name"] == name)


def reply(body, status=200):
    reason = {200: "OK", 400: "Bad Request", 500: "Internal Server Error"}[status]
    head = f"HTTP/1.1 {status} {reason}\r\nContent-Length: {len(body)}\r\n"
    if body:
        head += "Content-Type: text/plain\r\n"
    return head.encode() + b"Connection: close\r\n\r\n" + body


class PlanTests(unittest.TestCase):
    def test_original_steps_in_order_and_extra_reads_survive_both_switches(self):
        original = p.cc.frozen("v7/sync-read.json", p.REQUESTS)["profiles"]
        history = p.cc.frozen("v7/sync-read.expected.json", p.HISTORY)
        counts = {}
        for name, spec in PLANS.items():
            frozen = [s for s in spec["steps"] if "history" in s]
            self.assertEqual([s["history"] for s in frozen], history[name]["steps"])
            self.assertEqual([{k: v for k, v in s.items() if k != "history"} for s in frozen], original[name]["steps"])
            self.assertEqual(original[name]["symbols"].items() - spec["symbols"].items(), set())
            counts[name] = [len(spec[phase]) for phase in p.PHASES]
            names = [s["name"] for phase in p.PHASES for s in spec[phase]]
            self.assertEqual(len(names), len(set(names)))
            for phase in p.PHASES:
                steps = spec[phase]
                self.assertTrue(any("http" in item for item in steps))
                self.assertEqual([s["rpc"][1] for s in steps[-2:]], ["seaf_server.event", "seaf_server.stats"])
                for index, item in enumerate(steps):
                    path = item.get("http", {}).get("path", "")
                    for needle, channel in (("/block/", "stats"), ("/permission-check/", "event")):
                        if needle in path:
                            self.assertEqual(steps[index + 1]["rpc"], ["pop_event", "seaf_server." + channel])
        self.assertEqual(counts, {p.TREE: [29, 5, 5], p.ACCESS: [26, 7, 7], p.ENC: [22, 6, 6], p.NOTIFY: [6, 4, 6]})

    def test_restore_requires_prior_identity_and_never_replaces_a_symbol(self):
        value, mask = secrets.token_hex(20), secrets.token_hex(40)
        relay = {"encoded": probe.access.mask(value.encode(), mask).hex(), "mask": mask, "sha256": rpc.sha(value)}
        symbols = {}
        probe.restore(symbols, {"sync": relay})
        self.assertTrue(symbols["sync"] == value)
        for data, old in ((symbols, relay), ({}, relay | {"sha256": "wrong"})):
            with self.assertRaises(ValueError):
                probe.restore(data, {"sync": old})

    def test_stats_require_the_requested_block_bytes_and_call_window(self):
        item = step(p.ENC, "encrypted-block-stats")
        s = PLANS[p.ENC]["symbols"]
        expected = {"msg_type": "sync-file-download", "repo_id": s["enc"], "user_name": s["owner"], "bytes": 48}

        def response(stamp, size):
            event = {"ctime": stamp, "content": json.dumps(expected | {"bytes": size})}
            text = json.dumps({"ret": event})
            return text, json.loads(text), json.loads(text)

        record = {"clocks": [[100, 100_000_000_000], [101, 101_000_000_000]]}
        result = {"polls": {}}
        empty = ('{"ret":null}', {"ret": None}, {"ret": None})
        with patch.object(probe, "clocks", return_value=[102, 102_000_000_000]):
            with patch.object(probe, "call", side_effect=[empty, response(101, 48)]):
                case = probe.stats(None, item, (expected, record), result)
            self.assertEqual((case["bytes"], record["event_window"]), (48, [100, 102]))
            self.assertEqual(len(result["polls"][item["name"]]), 1)
            for stamp, size in ((99, 48), (103, 48), (101, 47)):
                with patch.object(probe, "call", return_value=response(stamp, size)), self.assertRaises(ValueError):
                    probe.stats(None, item, (expected, record), result)


class ObjectTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        root, _, _ = keys.restore(API, Path(tmp.name), "sqlite", None)
        cls.roots = {p.ENC: root, p.ACCESS: Path(tmp.name) / "v2", p.TREE: Path(tmp.name) / "v2"}

    def payload(self, profile):
        root = self.roots[profile]
        env = patch.dict(os.environ, {"SEAFILE_DATA_DIR": str(root / "seafile-data")})
        env.start()
        self.addCleanup(env.stop)
        state = rows.State(API, root, None, PLANS[profile]["symbols"])
        s = state.symbols
        s.update(sync=secrets.token_hex(20), virtual_sync=secrets.token_hex(20))
        return {"symbols": s, "heads": state.heads, "views": state.views, "owners": {"sync": s["owner"]},
                "notification": False}

    def test_partial_pack_and_frame_alignment(self):
        payload = self.payload(p.ENC)
        symbols = payload["symbols"]
        repo, oid = symbols["enc"], symbols["enc_root"]
        data = http.stored("fs", repo, oid).read_bytes()
        frame = oid.encode() + len(data).to_bytes(4, "big") + data
        wire = reply(frame, 500)
        with patch.object(http.access, "fetch", return_value=wire):
            case, _, _ = http.exchange(step(p.ENC, "pack-valid-then-missing"), payload)
        self.assertTrue(case["historical_match"])
        self.assertEqual(case["frames"], [{"id": oid, "size": len(data), "sha256": http.digest(data)}])
        for body in (frame[:43], frame[:-1], frame + frame, frame[:-1] + bytes([frame[-1] ^ 1]),
                     b"0" * 40 + frame[40:], frame[:40] + len(data).to_bytes(4, "little") + data):
            with self.assertRaises(ValueError):
                http.frames(body, [oid, symbols["missing_oid"]], repo, 500)
        for other in (wire[:-1], wire + b"\n", wire.replace(b"500 ", b"501 ")):
            with self.assertRaises(ValueError):
                http.parse(other, False)

    def test_virtual_tree_uses_source_storage_and_keeps_order(self):
        payload = self.payload(p.ACCESS)
        s = payload["symbols"]
        ordered = [s["near_root"], s["docs_root"]]
        for ids in (ordered, ordered[::-1]):
            with patch.object(http.access, "fetch", return_value=reply(http.compact(ids))):
                if ids == ordered:
                    case, _, _ = http.exchange(step(p.ACCESS, "virtual-tree"), payload)
                    self.assertEqual(case["items"], ids)
                else:
                    with self.assertRaises(ValueError):
                        http.exchange(step(p.ACCESS, "virtual-tree"), payload)
        with patch.object(http.access, "fetch", return_value=reply(http.compact(ordered))):
            with self.assertRaises(OSError):
                http.exchange(step(p.ACCESS, "virtual-tree"), payload | {"views": {}})

    def test_full_incremental_and_same_tree(self):
        payload = self.payload(p.TREE)
        for name in ("full-tree", "incremental-tree", "same-tree"):
            item = step(p.TREE, name)
            with patch.object(http.access, "fetch", return_value=reply(http.compact(item["history"]["http"]["body"]))):
                case, record, _ = http.exchange(item, payload)
            self.assertTrue(case["historical_match"])
            self.assertEqual(http.digest(http.access.canonical_wire(200, http.compact(item["history"]["http"]["body"]))), case["raw"])

    def test_accessible_sorts_only_the_old_projection_and_checks_grants(self):
        payload = self.payload(p.ACCESS)
        item = step(p.ACCESS, "accessible-shared-group-and-public")
        grants = item["history"]["http"]["body"]
        hashes = set()
        for records in (grants, grants[::-1]):
            with patch.object(http.access, "fetch", return_value=reply(http.compact(records))):
                case, _, _ = http.exchange(item, payload)
            self.assertTrue(case["historical_match"])
            hashes.add(case["raw"])
        self.assertEqual(len(hashes), 2)
        for records in (grants[1:], grants + grants[:1], [grants[0] | {"permission": "rw"}, *grants[1:]]):
            wire = reply(http.compact(records))
            with patch.object(http.access, "fetch", return_value=wire), self.assertRaises(ValueError):
                http.exchange(item, payload)

    def test_ciphertext_and_block_map_use_stored_length(self):
        payload = self.payload(p.ENC)
        s = payload["symbols"]
        data = http.stored("blocks", s["enc"], s["enc_block"]).read_bytes()
        with patch.object(http.access, "fetch", return_value=reply(data)):
            case, _, event = http.exchange(step(p.ENC, "encrypted-block"), payload)
        self.assertTrue(case["historical_match"])
        self.assertEqual(event, {"msg_type": "sync-file-download", "repo_id": s["enc"], "user_name": s["owner"],
                                 "bytes": 48})
        for name, body in (("encrypted-block", bytes(48)), ("encrypted-block-map", b"[47]")):
            with patch.object(http.access, "fetch", return_value=reply(body)), self.assertRaises(ValueError):
                http.exchange(step(p.ENC, name), payload)


class NotificationTests(unittest.TestCase):
    def setUp(self):
        self.key = secrets.token_hex(32)
        self.s = dict(PLANS[p.NOTIFY]["symbols"], sync=secrets.token_hex(20))
        self.stamp = 1_780_000_000
        self.claims = {"exp": self.stamp + http.LIFETIME, "repo_id": self.s["origin"], "username": self.s["owner"]}
        self.payload = {"symbols": self.s, "owners": {"sync": self.s["owner"]}, "heads": {}, "views": {},
                        "notification": True}
        env = patch.dict(os.environ, {"ENABLE_NOTIFICATION_SERVER": "true", "JWT_PRIVATE_KEY": self.key,
                                      "INNER_NOTIFICATION_SERVER_URL": "http://127.0.0.1:1"})
        env.start()
        self.addCleanup(env.stop)

    def body(self, claims, alg="HS256", key=None):
        header = http.base64url(http.compact({"alg": alg, "typ": "JWT"}))
        message = header + b"." + http.base64url(http.compact(claims))
        signature = http.base64url(hmac.digest((key or self.key).encode(), message, "sha256"))
        return http.compact({"jwt_token": (message + b"." + signature).decode()})

    def test_only_validated_expiry_and_signature_vary(self):
        probe.notification_environment(True)
        raw, normalized = set(), []
        for claims in (self.claims, self.claims | {"exp": self.claims["exp"] + 1}, dict(reversed(self.claims.items()))):
            body = self.body(claims)
            samples = [[t, t * 10**9] for t in (self.stamp, self.stamp + 1)]
            reply_mock = patch.object(http.access, "fetch", return_value=reply(body))
            with reply_mock, patch.object(http, "clocks", side_effect=samples):
                case, record, _ = http.exchange(step(p.NOTIFY, "notification-jwt"), self.payload)
            raw.add(record["wire_sha256"])
            normalized.append(record["normalized_sha256"])
            self.assertTrue(case["historical_match"] and case["raw"] == normalized[-1])
            report = rpc.canonical([case, record])
            values = (self.s["sync"], self.key, json.loads(body)["jwt_token"])
            self.assertFalse(any(value in report for value in values))
        self.assertEqual(len(raw), 3)
        self.assertEqual(normalized[0], normalized[1])
        self.assertNotEqual(normalized[0], normalized[2])

    def test_rejects_wrong_identity_time_signature_and_algorithm(self):
        invalid = [self.body(self.claims | change) for change in (
            {"repo_id": self.s["private"]}, {"username": self.s["reader"]}, {"exp": self.claims["exp"] - 1},
            {"exp": self.claims["exp"] + 1}, {"extra": True})]
        invalid += [self.body(self.claims, key=secrets.token_hex(32)), self.body(self.claims, alg="HS512")]
        for body in invalid:
            with self.assertRaises(ValueError):
                http.notification(body, self.s["origin"], self.s["owner"], [self.stamp] * 2)


if __name__ == "__main__":
    unittest.main()
