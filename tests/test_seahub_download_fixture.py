"""检查模拟回调的冻结边界、精确请求、响应范围和脱敏证据。"""

from copy import deepcopy
from email.message import Message
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import read_rpc_matrix as rpc
    import seahub_download_fixture as fixture
    import seahub_download_probe as probe

API = SimpleNamespace(digest=lambda value: rpc.sha(rpc.canonical(value)))
STAMP = 1764000000
CLOCK = [STAMP, STAMP * 10**9]


class PlanTests(unittest.TestCase):
    def test_frozen_requests_and_responses_remain_in_order(self):
        profiles = fixture.plan()
        for name, path, source, offset in ((fixture.ROOT, "download", fixture.download, 34),
                                           (fixture.NESTED, "zip", fixture.archive, 21)):
            checksum = source.DOWNLOAD if name == fixture.ROOT else source.ZIP
            frozen = fixture.cc.frozen(f"v7/{path}.json", checksum)["profiles"][source.BROWSER]
            original = frozen["steps"][offset:]
            keys = {s["name"] for s in original}
            actual = [s for s in profiles[name]["steps"] if s["name"] in keys]
            self.assertEqual([s["name"] for s in actual], [s["name"] for s in original])
            for step, expected in zip(actual, original, strict=True):
                self.assertEqual(API.digest({k: step[k] for k in expected}), API.digest(expected))
            used = {API.digest(s["callback"]) for s in actual}
            self.assertTrue(all(API.digest(rule) in used for rule in frozen["seahub"]))

    def test_three_phases_poll_after_each_download_and_drain_at_exit(self):
        lengths = {}
        for name, spec in fixture.plan().items():
            lengths[name] = tuple(len(spec[p]) for p in fixture.PHASES)
            for phase in fixture.PHASES:
                steps = spec[phase]
                for i, step in enumerate(steps):
                    if "http" in step:
                        self.assertEqual(steps[i + 1]["rpc"], fixture.download.STATS)
                self.assertEqual(steps[-2]["rpc"], fixture.download.STATS)
                self.assertEqual(steps[-1]["rpc"], ["pop_event", "seaf_server.event"])
        self.assertEqual(lengths, {fixture.ROOT: (69, 9, 7), fixture.NESTED: (34, 6, 4), fixture.SEALED: (11, 7, 7)})

    def test_query_bytes_and_absent_callback_are_preserved(self):
        rows = [s for s in fixture.plan()[fixture.ROOT]["steps"] if "?" in s.get("http", {}).get("path", "")]
        self.assertTrue(all("query" not in s["http"] for s in rows))
        accepted = [s["http"]["path"].split("?")[1] for s in rows if s["callback"]]
        self.assertEqual(accepted, ["op=view&op=unknown", "OP=view", "op=view;op=unknown"])
        rejected = [s for s in rows if not s["callback"]]
        self.assertEqual([s["status"] for s in rejected], [400] * 6)
        self.assertEqual([s["name"] for s in rejected if s["error"] == "No operation\n"],
                         ["encoded-op-key", "empty-op"])

    def test_synthetic_link_does_not_appear_in_the_report_label(self):
        step = fixture.share_link("sample", "$repo", "/sample")
        token = step["callback"]["request"]["token"]
        self.assertNotIn(token, step["name"])
        self.assertIn(token, step["http"]["path"])

    def test_trace_checks_missing_callback_and_disallows_unregistered_directory_route(self):
        rows = fixture.plan()[fixture.NESTED]["steps"]
        for label in ("share-download", "directory-route"):
            step = next(s for s in rows if s["name"] == label)
            spec = {phase: [] for phase in fixture.PHASES}
            spec["steps"] = [step]
            callback = ({"kind": "share", "status": 200, "request": "x", "response": "y"}
                        if label == "share-download" else None)
            case = {"phase": "steps", "name": label, "method": "GET", "request": API.digest(step["http"]),
                    "connection": "close", "status": step["status"], "raw": "x", "callback": callback,
                    "route": step["http"]["path"].split("/")[1]}
            item = {"request_sha256": "x", "wire_sha256": "y", "callback_sha256": "z" if callback else None}
            result = {"cases": [case], "issued": {}, "previous": [], "input_sha256": "start",
                      "stopped": dict.fromkeys(fixture.PHASES, "start"), "http": {label: item}}
            fixture.check_trace(API, fixture.NESTED, spec, result)
            for change in ({"status": 500}, {"callback": None if callback else {}}, {"request": "other"}):
                invalid = {**result, "cases": [{**case, **change}]}
                with self.assertRaises(ValueError):
                    fixture.check_trace(API, fixture.NESTED, spec, invalid)
            item["callback_sha256"] = None if callback else "unexpected"
            with self.assertRaises(ValueError):
                fixture.check_trace(API, fixture.NESTED, spec, result)


class CallbackTests(unittest.TestCase):
    def setUp(self):
        self.query = {"repo": "$repo", "op": "download", "token": "test-only", "cookie": "test-cookie",
                      "file": "文件.txt"}
        self.step = {"callback": {"request": self.query, "status": 200, "response": {"user": "test-user"}},
                     "http": {"headers": fixture.AGENT}}
        self.line = b"POST /seafile/api/v2.1/internal/repos/example/check-access/ HTTP/1.1\r\n"
        self.headers = Message()
        for key, value in (("Host", "127.0.0.1:8000"), ("Content-Type", "application/json"),
                           ("User-Agent", "Seafile Server"), ("Cookie", "test-cookie"),
                           ("Authorization", "synthetic a.b.c")):
            self.headers[key] = value
        self.body = ('{"op":"download","token":"test-only","path":"文件.txt","ip_addr":"192.0.2.10",'
                     '"user_agent":"fixture/7"}').encode()

    def verify(self, *, body=None, headers=None, line=None, valid=True, ttl=300):
        claims = json.dumps({"is_internal": True, "exp": STAMP + ttl})
        with patch.object(probe, "internal_token", return_value=valid), \
                patch.object(probe, "decode_segment", return_value=claims), \
                patch.object(probe, "clocks", return_value=CLOCK):
            return probe.verify_callback(self.step, "/seafile/", {"repo": "example"}, "local", CLOCK,
                                         line or self.line, headers or self.headers, body or self.body)

    def test_exact_target_body_and_metadata_never_echo_values(self):
        case, response = self.verify()
        self.assertEqual(case.keys(), {"kind", "request", "status", "response"})
        self.assertEqual(case["response"], probe.digest(response))
        for field in ("test-only", "test-cookie", "test-user", "synthetic"):
            self.assertNotIn(field, json.dumps(case))
        for change in ({"line": self.line.replace(b"/seafile/", b"/")}, {"valid": False}, {"ttl": 301},
                       {"body": self.body.replace(b":", b": ")}, {"body": self.body.replace(b"download", b"view")},
                       {"body": self.body.replace(b"192.0.2.10", b"127.0.0.1")}):
            with self.assertRaises(ValueError):
                self.verify(**change)
        for field in ("Cookie", "User-Agent", "Authorization", "Content-Type"):
            headers = deepcopy(self.headers)
            headers[field] = "duplicate"
            with self.assertRaises(ValueError):
                self.verify(headers=headers)

    def test_cookie_only_and_file_share_omit_unused_fields(self):
        self.query["token"] = None
        body = probe.callback_fields(self.query, {})
        self.assertEqual(json.loads(body), {"op": "download", "path": self.query["file"], "ip_addr": "127.0.0.1"})
        fields = probe.callback_fields({"token": "unit", "cookie": None}, {})
        self.assertEqual(fields, b'{"token":"unit","ip_addr":"127.0.0.1"}')

    def test_empty_error_response_is_distinct_from_json_null(self):
        self.step["callback"].update(status=403, response=None)
        case, response = self.verify()
        self.assertEqual(response, b"")
        self.assertEqual(case["response"], probe.digest(b""))


class ResponseTests(unittest.TestCase):
    def test_etag_scope_and_order_are_checked_before_normalization(self):
        oid = "a" * 40
        head = (f"HTTP/1.1 200 OK\r\nETag: {oid}\r\nCache-Control: private, no-cache\r\n"
                "Content-Length: 1\r\nConnection: close").encode()

        def check(raw):
            return probe.parse_head(raw, "repos", 200, "$small", {"small": oid})

        self.assertEqual(check(head)[2], b"HTTP/1.1 200\r\ncache-control: private, no-cache\r\n"
                         b"connection: close\r\ncontent-length: 1\r\netag: $small")
        for wrong in (head.replace(oid.encode(), b"b" * 40), head.replace(b"private", b"public"),
                      head + b"\r\nContent-Length: 1", head + b"\r\nSet-Cookie: synthetic"):
            with self.assertRaises(ValueError):
                check(wrong)
        cached = b"HTTP/1.1 304 Not Modified\r\nContent-Length: 0\r\nConnection: close"
        probe.parse_head(cached, "f", 304, None, {})
        with self.assertRaises(ValueError):
            probe.parse_head(cached + b"\r\nETag: unexpected", "f", 304, None, {})

    def test_plain_error_preserves_trailing_newlines(self):
        steps = fixture.plan()[fixture.ROOT]["steps"]
        step = next(s for s in steps if s["name"] == "seahub-missing-file")
        for body in (b"Invalid file_path\n", b"Invalid file_path\n\n"):
            headers = {"Content-Length": str(len(body))}
            if body.endswith(b"\n\n"):
                self.assertIsNone(probe.check_body(step, {}, {}, headers, body))
            else:
                with self.assertRaises(ValueError):
                    probe.check_body(step, {}, {}, headers, body)
