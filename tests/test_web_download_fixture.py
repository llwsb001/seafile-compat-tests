"""独立检查下载场景的输入、字节边界、动态字段校验和停服证据。"""

from copy import deepcopy
from email.utils import formatdate
import json
from pathlib import Path
import secrets
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import read_rpc_matrix as rpc
    import web_download_fixture as fixture
    import web_download_http as http
    import web_download_probe as probe


STAMP = 1764000000
OID = "a" * 40
API = SimpleNamespace(digest=lambda obj: rpc.sha(rpc.canonical(obj)))


class PlanTests(unittest.TestCase):
    def test_preserves_frozen_steps_inputs_and_order(self):
        plans = fixture.plan()
        browser = fixture.cc.frozen("v7/download.json", fixture.DOWNLOAD)["profiles"][fixture.BROWSER]
        auth = fixture.cc.frozen("v7/auth.json", fixture.AUTH)["profiles"]
        self.assertEqual(plans.keys(), fixture.CONFIG.keys())
        for key in ("c_setup", "inputs", "symbols"):
            self.assertEqual(plans["internal"][key], browser[key])
        counts = {}
        for name, plan in plans.items():
            original = browser if name == "internal" else auth[name]
            self.assertEqual(original["symbols"], plan["symbols"])
            counts[name] = []
            for phase in fixture.PHASES:
                if phase not in plan:
                    continue
                expected = original.get(phase, [])
                if name == "internal":
                    expected = expected[:34]
                actual = plan[phase]
                labels = {row["name"] for row in expected}
                self.assertEqual([row for row in actual if row["name"] in labels], expected)
                counts[name].append(sum(row.get("concurrency", 1) for row in actual))
                for i, row in enumerate(actual):
                    if "http" in row:
                        self.assertTrue(row["http"]["path"].startswith(("/files/", "/blks/")))
                        self.assertEqual(actual[i + 1]["rpc"], fixture.STATS)
                self.assertEqual(actual[-2]["rpc"], fixture.STATS)
                self.assertEqual(actual[-1]["rpc"], ["pop_event", "seaf_server.event"])
        self.assertEqual(counts, {"internal": [153, 9, 15], fixture.LIFE: [23, 5],
                                  fixture.ACCOUNT: [16, 8], fixture.EXPIRY: [13]})

    def test_configuration_and_input_sizes(self):
        for backend in ("sqlite", "mysql"):
            base = fixture.config(backend, "internal")
            self.assertIn(f"type={backend}\n", base)
            self.assertTrue(base.endswith("use_go_fileserver=false\n"))
            self.assertEqual(fixture.config(backend, fixture.LIFE), base + "worker_threads=1\n")
            self.assertEqual(fixture.config(backend, fixture.EXPIRY), base + "web_token_expire_time=1\n")
            self.assertEqual(fixture.config(backend, fixture.ACCOUNT), base)
        inputs = probe.bodies(fixture.plan()["internal"]["inputs"])
        self.assertEqual({k: len(v) for k, v in inputs.items()},
                         {"small_source": 25, "large_source": 9437189, "empty_source": 0})
        self.assertEqual(http.digest(http.SEALED), "49a79673ffa3a230ad490d605e2558e0c0647034c3f3fefdaf9680d88de4edb9")

    def test_kelvin_view_uses_the_same_encoded_name_and_checks_each_event(self):
        steps = fixture.plan()["internal"]["steps"]
        path = "/files/{view}/a.m%E2%84%AAv"
        self.assertEqual([s for s in steps if s["name"].startswith("kelvin-")], [
            fixture.get("kelvin-full", path),
            {"name": "kelvin-full-stats", "rpc": fixture.STATS},
            fixture.get("kelvin-range", path, {"Range": "bytes=0-3"}),
            {"name": "kelvin-range-stats", "rpc": fixture.STATS},
        ])

    def test_trace_requires_order_actual_http_and_stop(self):
        step = fixture.get("block-wrong-op", fixture.BLOCK, connection="silent")
        case = {"name": step["name"], "request": API.digest(step["http"]), "route": "blks",
                "method": "GET", "status": None, "connection": "silent", "phase": "steps", "raw": "x"}
        run = {"issued": {}, "previous": [], "cases": [case], "input_sha256": "start", "stopped": {"steps": "start"},
               "http": {step["name"]: {"wire_sha256": "x", "request_sha256": "y"}}}

        def check(value):
            fixture.check_trace(API, fixture.ACCOUNT, {"steps": [step]}, value)

        check(run)
        for changed in ({"cases": []}, {"stopped": {"steps": "changed"}}, {"stopped": {}}):
            with self.assertRaises(ValueError):
                check({**run, **changed})
        for changed in ({"status": 403}, {"phase": "after_restart"}, {"request": ""}, {"route": "files"}):
            with self.assertRaises(ValueError):
                check({**run, "cases": [{**case, **changed}]})


class WireTests(unittest.TestCase):
    def test_only_bound_object_and_clock_are_normalized(self):
        date = formatdate(STAMP, usegmt=True)
        head = (f"HTTP/1.1 200 OK\r\nETag: {OID}\r\nLast-Modified: {date}\r\n"
                "Cache-Control: max-age=3600\r\nContent-Length: 25").encode()

        def parse(value):
            return http.parse_head(value, [STAMP, STAMP], ("$small", OID), True)

        code, _, rows, raw, stamp = parse(head)
        self.assertEqual((code, stamp), (200, STAMP))
        self.assertIn(["etag", "$small"], rows)
        self.assertEqual(raw, b"HTTP/1.1 200\r\ncache-control: max-age=3600\r\ncontent-length: 25\r\n"
                         b"etag: $small\r\nlast-modified: <http-date>")
        for wrong in (head.replace(OID.encode(), b"b" * 40), head.replace(b"200 OK", b"201 OK"),
                      head.replace(date.encode(), formatdate(STAMP + 1, usegmt=True).encode()),
                      head + b"\r\ncontent-length: 25", head.replace(b"max-age=3600", b"max-age=300")):
            with self.assertRaises(ValueError):
                parse(wrong)

    def test_conditionals_retain_file_etag_but_block_has_none(self):
        head = b"HTTP/1.1 304 Not Modified\r\nContent-Length: 0"
        http.parse_head(head, [STAMP, STAMP], None, False)
        tagged = head + b"\r\nETag: " + OID.encode()
        http.parse_head(tagged, [STAMP, STAMP], ("$secret", OID), False)
        for wrong, expected in ((tagged, None), (head, ("$secret", OID))):
            with self.assertRaises(ValueError):
                http.parse_head(wrong, [STAMP, STAMP], expected, False)

    def test_content_disposition_decodes_one_segment_and_preserves_escapes(self):
        for name, fallback in (("a%2Fb.txt", "a/b.txt"), ("a%22b%5Cc.txt", "a_b_c.txt"),
                               ("%E6%96%87.txt", "download.txt"), ("report.%E6%96%87", "download"), ("", "")):
            mime = "text/plain; charset=gbk" if name.endswith(".txt") else "application/octet-stream"
            headers = {"Content-Disposition": f"inline;filename*=utf-8''{name};filename=\"{fallback}\"",
                       "X-Content-Type-Options": "nosniff", "Content-Type": mime}
            path = "/files/example/" + name + "/ignored"
            http.check_disposition(path, {}, headers, "download-link", 206)
            with self.assertRaises(ValueError):
                http.check_disposition(path, {}, headers, "download-link", 200)
            with self.assertRaises(ValueError):
                http.check_disposition(path, {}, {**headers, "Content-Disposition": "inline"}, "view", 200)

    def test_block_firefox_encoding_and_absence_of_mime_type(self):
        path = "/blks/example/" + OID
        header = {"Content-Disposition": f"attachment;filename*=\"utf-8' '{OID}\""}
        spec = {"headers": {"user-agent": "FIREFOX"}}
        http.check_disposition(path, spec, header, "downloadblks", 200)
        with self.assertRaises(ValueError):
            http.check_disposition(path, {}, header, "downloadblks", 200)
        with self.assertRaises(ValueError):
            http.check_disposition(path, spec, {**header, "Content-Type": "text/plain"}, "downloadblks", 200)

    def test_kelvin_mime_keeps_the_encoded_filename_and_ascii_fallback(self):
        payload = probe.bodies(fixture.plan()["internal"]["inputs"])["small_source"]
        disposition = "inline;filename*=utf-8''a.m%E2%84%AAv;filename=\"download\""
        for name, status, body, event in (("kelvin-full", 200, payload, 25), ("kelvin-range", 206, payload[:4], 0)):
            headers = {"Content-Length": str(len(body)), "Content-Type": "video/x-matroska",
                       "Content-Disposition": disposition, "X-Content-Type-Options": "nosniff"}
            if status == 200:
                headers["Access-Control-Allow-Origin"] = "*"
            else:
                headers.update({"Accept-Ranges": "bytes", "Content-Range": "bytes 0-3/25"})

            def check(h, data):
                return http.check_body(name, status, h, data, fixture.KELVIN, {}, "view", payload)

            self.assertEqual(check(headers, body), event)
            for wrong in ({"Content-Type": "application/octet-stream"},
                          {"Content-Disposition": disposition.replace("download", "download.mkv")},
                          {"Content-Disposition": disposition.replace("a.m%E2%84%AAv", "a.mkv")}):
                with self.subTest(name=name, wrong=wrong), self.assertRaises(ValueError):
                    check({**headers, **wrong}, body)
            with self.assertRaises(ValueError):
                check(headers, b"\0" + body[1:])

    def test_range_payload_boundary_and_statistic(self):
        payload = probe.bodies(fixture.plan()["internal"]["inputs"])["large_source"]
        for name, reported in (("large-file-ends-at-exact-byte", len(payload)),
                               ("range-across-large-file-chunks", 0), ("range-over-buffer", 0)):
            start, end = http.RANGES[name]
            data = payload[start:end + 1]
            headers = {"Content-Length": str(len(data)), "Accept-Ranges": "bytes", "Content-Type": "application/octet-stream",
                       "Content-Range": f"bytes {start}-{end}/{len(payload)}", "X-Content-Type-Options": "nosniff",
                       "Content-Disposition": "attachment;filename*=utf-8''large.bin;filename=\"large.bin\""}

            def check(h, chunk):
                return http.check_body(name, 206, h, chunk, "/files/example/large.bin", {}, "download", payload)

            self.assertEqual(check(headers, data), reported)
            with self.assertRaises(ValueError):
                check(headers, data[:-1] + b"\0")
            with self.assertRaises(ValueError):
                check({**headers, "Content-Range": "bytes */0"}, data)

    def test_preserve_error_bytes_including_double_newline(self):
        for name, expected in (("missing-file", b"Invalid file id\n\n"), ("folder-not-file", b"(null)\n")):
            status = 400 if name == "missing-file" else 500
            headers = {"Content-Length": str(len(expected))}
            self.assertEqual(http.check_body(name, status, headers, expected, "", {}, None, None), 0)
            with self.assertRaises(ValueError):
                http.check_body(name, status, headers, expected[:-1], "", {}, None, None)

    def test_silence_requires_open_socket_and_full_observation(self):
        sock = Mock()
        for data in (b"", b"H"):
            sock.recv.return_value = data
            with self.assertRaises(ValueError):
                http.fetch(sock, b"request", "silent")
        sock.recv.side_effect = TimeoutError
        with patch.object(http.time, "monotonic_ns", side_effect=[0, 999_999_999, 0, 1_000_000_000]):
            with self.assertRaises(ValueError):
                http.fetch(sock, b"request", "silent")
            self.assertEqual(http.fetch(sock, b"request", "silent"), b"")

    def test_reuse_and_abort_do_not_wait_for_normal_eof(self):
        head = b"HTTP/1.1 200 OK\r\nContent-Length: 1024\r\n\r\n"
        for mode, size in (("open", 1024), ("abort", 512)):
            sock = Mock()
            sock.recv.side_effect = [head[:20], head[20:], b"x" * size]
            self.assertEqual(http.fetch(sock, b"req", mode), head + b"x" * size)
            sock.recv.side_effect = [head, b"x", b""]
            with self.assertRaises(ValueError):
                http.fetch(sock, b"req", mode)


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.plan = {"symbols": {"repo": str(uuid4()), "small": OID, "owner": "owner@example.test"},
                     "inputs": {}, "previous": None, "steps": [], "save": None}
        self.session = probe.Session(None, self.plan, {"cases": [], "polls": {}})

    def test_handoff_only_accepts_previous_issue_and_never_logs_it(self):
        alias = "restart"
        mask = secrets.token_hex(36)
        token = str(uuid4())
        raw = {"ret": token}
        with patch.object(probe.web, "call", return_value=(json.dumps(raw), raw, raw)):
            case = self.session.rpc(fixture.issue(alias))
        self.plan.update(save=alias, mask=mask)
        self.session.run()
        result = self.session.out
        self.assertNotIn(token, json.dumps([case, result]))
        self.assertEqual(result["issued"][alias], rpc.sha(token))
        relay = {"encoded": result.pop("relay"), "mask": mask, "alias": alias, "sha256": result["issued"][alias]}
        next_session = probe.Session(None, {**self.plan, "previous": relay}, {})
        self.assertEqual(next_session.tokens[alias], token)
        self.assertNotIn(token, json.dumps(next_session.out))
        with self.assertRaises(ValueError):
            probe.Session(None, {**self.plan, "previous": {**relay, "sha256": "wrong"}}, {})

    def test_eight_connections_require_exactly_one_winner(self):
        step = {"name": "one", "concurrency": 8}
        for count in (0, 2, 1):
            replies = [({"status": code}, {}, None) for code in [200] * count + [403] * (8 - count)]
            with patch.object(self.session, "request", side_effect=replies):
                if count != 1:
                    with self.assertRaises(ValueError):
                        self.session.http(step)
                else:
                    self.session.http(step)
                    self.assertEqual([x["status"] for x in self.session.out["cases"]], [200] + [403] * 7)

    def test_no_unexpected_event_and_no_partial_size_reported(self):
        expected = {"msg_type": "web-file-download", "user_name": self.plan["symbols"]["owner"],
                    "repo_id": self.plan["symbols"]["repo"], "bytes": 25}
        raw = {"ret": {"content": json.dumps(expected), "ctime": STAMP}}
        record = {"http_clocks": [[STAMP, STAMP * 10**9]]}
        step = {"name": "stats", "rpc": fixture.STATS}
        with patch.object(probe, "call", return_value=(json.dumps(raw), raw, deepcopy(raw))), \
                patch.object(probe, "clocks", return_value=record["http_clocks"][0]):
            with self.assertRaises(ValueError):
                self.session.pop(step)
            self.session.event = {**expected, "bytes": 5}, record
            with self.assertRaises(ValueError):
                self.session.pop(step)
            self.session.event = expected, record
            self.assertEqual(self.session.pop(step)["bytes"], 25)
            self.assertIsNone(self.session.event)
