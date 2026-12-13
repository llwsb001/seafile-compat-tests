"""冻结表单输入、原始响应字节、客户端投影、流式写入和事件的离线回归。"""

from copy import deepcopy
from io import BytesIO
import json
from pathlib import Path
import secrets
import socket
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import multipart_http as http
    import multipart_plan as plan
    import multipart_probe as probe
    import read_rpc_matrix as rpc

PROFILE = plan.plan()
STEPS = {s["name"]: s for phase in plan.PHASES for s in PROFILE[phase]}
AJAX = "upload-empty-and-unicode-in-one-ajax-call"
HEAD = "a" * 40
STAMP = 1764000000
CORS = (b"Access-Control-Allow-Headers: x-requested-with, content-type, content-range, content-disposition, "
        b"accept, origin, authorization\r\nAccess-Control-Allow-Methods: GET, POST, PUT, PATCH, DELETE, OPTIONS\r\n"
        b"Access-Control-Allow-Origin: *\r\nAccess-Control-Max-Age: 86400\r\n")


def wire(body, status=b"200 OK", cors=CORS, mime=b"application/json; charset=utf-8"):
    return (b"HTTP/1.1 " + status + b"\r\n" + cors + f"Content-Length: {len(body)}\r\n".encode()
            + b"Content-Type: " + mime + b"\r\nConnection: close\r\n\r\n" + body)


def parse(name, data, **record):
    return http.parse(STEPS[name], data, [STAMP, STAMP], HEAD, {}, record)


class Inputs(unittest.TestCase):
    def test_frozen_requests_and_historical_projection(self):
        original = plan.cc.frozen("v7/upload.json", plan.UPLOAD)["profiles"][plan.PROFILE]
        history = plan.cc.frozen("v7/upload.expected.json", plan.HISTORY)[plan.PROFILE]
        for key in ("snapshot", "management", "symbols"):
            self.assertEqual(PROFILE[key], original[key])
        for phase in ("c_setup", *plan.PHASES):
            frozen = [step for step in PROFILE[phase] if "history" in step]
            self.assertEqual([step["history"] for step in frozen], history[phase])
            self.assertEqual([{k: v for k, v in step.items() if k not in ("history", "writes")}
                              for step in frozen], original[phase])
        self.assertEqual(sum("history" in s for s in STEPS.values()), 23)
        self.assertEqual(len(STEPS), 46)
        self.assertEqual([e["mtime"] for e in STEPS[AJAX]["writes"]], [1695809903, 1695809904])

    def test_original_v7_encoded_bytes(self):
        # 由 compare_fileserver.multipart_body 单独编码冻结输入。包含最终 CRLF 和空文件头部。
        original = [
            (403, "c22a3d726b7ed119dd439bde714b527c1dc39dee119ee5e8b4815863857e008c"),
            (404, "4bdf4bf5c5935a0ed90a37d58a638079398ab9a73a6fca6b4453fae6e8b7372d"),
            (579, "dce513a64d8e80f6130318f3ab19c571153171fc4bf4728fb68aa0806ec992f8"),
            (415, "35ab5c7c2c5a70399859a9a7652f55814a8e53c505a7d7043508327c0ab96a0c"),
            (418, "e4d55e5a40d7025810fd3aaff55b1bd7c9f244851afd209b5c744419748180fc"),
            (301, "a1a17ad3f5d2f6f4dc3fcc55b08b7220f6e105e0611b2c14ce8b9fc84bf2efdc"),
        ]
        actual = []
        for step in STEPS.values():
            if "history" in step and "writes" in step:
                mime, payload = http.multipart_body(step["http"]["multipart"])
                self.assertEqual(mime, "multipart/form-data; boundary=sqlite-v7-fixture-form-boundary")
                actual.append((len(payload), http.digest(payload)))
        self.assertEqual(actual, [original[0], *original])

    def test_interrupted_upload_sends_frozen_prefix_and_shuts_down_write_half(self):
        spec = STEPS["interrupt-first-upload-mid-body"]["http"]
        headers, payload = http.request_bytes(spec, {"upload": "synthetic"})
        self.assertTrue(headers.startswith(b"POST /upload-api/synthetic?ret-json=1 HTTP/1.1\r\n"))
        self.assertIn(b"Content-Length: 403\r\n", headers)
        with patch.object(socket, "create_connection") as connect:
            peer = connect.return_value.__enter__.return_value
            peer.makefile.return_value = BytesIO()
            sent, response = http.fetch(spec, headers, payload)
            peer.sendall.assert_called_once_with(headers + payload[:363])
            peer.shutdown.assert_called_once_with(socket.SHUT_WR)
            self.assertEqual((len(sent), response), (363, b""))
        name = "interrupt-first-upload-mid-body"
        self.assertTrue(parse(name, b"", sent_bytes=363, content_length=403)["historical_match"])
        for size, data in ((403, b""), (363, wire(b""))):
            with self.assertRaises(rpc.MatrixError):
                parse(name, data, sent_bytes=size, content_length=403)

    def test_stream_must_reach_private_temp_file_before_second_write(self):
        spec = STEPS["stream-two-ids"]["http"]
        _, payload = http.request_bytes(spec, {"upload": "synthetic"})
        with TemporaryDirectory() as tmp, patch.object(http, "TEMP", Path(tmp)):
            file = Path(tmp) / "part"
            file.write_bytes(b"A\0B\r\n0123")
            file.chmod(0o600)
            http.streamed_prefix(spec, payload[:65536])
            file.chmod(0o644)
            with self.assertRaises(rpc.MatrixError):
                http.streamed_prefix(spec, payload[:65536])
            file.chmod(0o600)
            file.write_bytes(b"A\0B\r\nwrong")
            with self.assertRaises(rpc.MatrixError):
                http.streamed_prefix(spec, payload[:65536])


class Responses(unittest.TestCase):
    def test_ajax_order_unicode_spacing_length_and_connection_tail(self):
        entries = STEPS[AJAX]["history"]["http"]["body"]
        body = json.dumps(entries, ensure_ascii=False).encode()
        good = wire(body, mime=b"text/plain")
        self.assertTrue(parse(AJAX, good)["historical_match"])
        for other in (wire(body), good + b"x", good.replace(b"170\r\n", b"169\r\n"),
                      good.replace(b"Connection: close", b"Connection: close\r\nConnection: close"),
                      good.replace(b"content-range, ", b""), good.replace(b'": ', b'":'),
                      wire(json.dumps(entries[::-1], ensure_ascii=False).encode(), mime=b"text/plain"),
                      wire(json.dumps(entries).encode(), mime=b"text/plain")):
            with self.subTest(wire=other), self.assertRaises(rpc.MatrixError):
                parse(AJAX, other)

    def test_multifile_ids_use_tab_in_reverse_order(self):
        ids = [b"ea136d60a2b9c1c321fe4283850c26328a31a6fe", b"dcc6845b21e193e96514e4e4ed5d083efd090e20"]
        name = "stream-two-ids"
        self.assertEqual(parse(name, wire(b"\t".join(ids)))["size"], 81)
        for body in (b"\n".join(ids), b"\t".join(ids[::-1])):
            with self.assertRaises(rpc.MatrixError):
                parse(name, wire(body))

    def test_early_failure_and_callback_have_distinct_headers_and_raw_newline(self):
        early = b'{"error": "Access token not found."}'
        self.assertEqual(parse("expired-on-restart", wire(early, b"403 Forbidden", b""))["status"], 403)
        with self.assertRaises(rpc.MatrixError):
            parse("expired-on-restart", wire(early, b"403 Forbidden"))
        body = b'{"error": "File does not exist.\n"}'
        self.assertEqual(parse("absent-update-api", wire(body, b"441 DERP"))["status"], 441)
        for wrong in (wire(body, b"441 Unknown"), wire(body.replace(b"\n", b"\\n"), b"441 DERP")):
            with self.assertRaises(rpc.MatrixError):
                parse("absent-update-api", wrong)
        short = CORS.replace(b"content-range, content-disposition, ", b"")
        self.assertEqual(parse("absent-update-ajax", wire(body, b"441 DERP", short))["status"], 441)
        with self.assertRaises(rpc.MatrixError):
            parse("absent-update-ajax", wire(body, b"441 DERP"))

    def test_head_verified_against_branch_before_normalization(self):
        name = "capture-head"
        body = json.dumps({"is_corrupted": 0, "head_commit_id": HEAD}).encode()
        raw = wire(body, cors=b"", mime=b"text/plain")
        self.assertTrue(parse(name, raw)["historical_match"])
        with self.assertRaises(rpc.MatrixError):
            parse(name, raw.replace(HEAD.encode(), b"b" * 40))


class Observations(unittest.TestCase):
    def test_relay_is_bound_to_issuer_and_original_response_spacing_is_significant(self):
        token, key = secrets.token_hex(20), secrets.token_hex(40)
        raw = {"ret": token}
        evidence = []
        for text in (json.dumps(raw), rpc.canonical(raw)):
            report = {}
            session = probe.Session(None, {"symbols": {"repo": "r", "owner": "owner"}, "head": HEAD,
                                           "masks": {"sync": key}, "files": {}, "previous": {}}, report)
            with patch.object(probe, "call", return_value=(text, raw, raw)):
                case = session.rpc(STEPS["issue-sync-token"])
            evidence.append(case["raw"])
            self.assertTrue(case["historical_match"])
            self.assertFalse(token in rpc.canonical([case, report]))
            item = {"encoded": report["relay"]["sync"], "mask": key, "sha256": report["issued"]["sync"]}
            self.assertEqual(probe.resumed({"sync": item})["sync"], token)
            with self.assertRaises(rpc.MatrixError):
                probe.resumed({"sync": {**item, "sha256": "0" * 64}})
        self.assertNotEqual(*evidence)

    def test_upload_stats_use_full_form_except_update_api(self):
        record = {"head": HEAD, "content_length": 579}
        expected = probe.event_plan(STEPS[AJAX], record, "r", "owner")
        self.assertEqual(expected["stats"]["bytes"], 579)
        self.assertEqual(expected["event"]["commit_id"], HEAD)
        self.assertEqual(probe.event_plan(STEPS["update-existing-file"], record, "r", "owner").keys(), {"event"})
        self.assertEqual(probe.event_plan(STEPS["absent-update-ajax"], record, "r", "owner"), {})
        self.assertEqual(probe.event_plan(STEPS["stream-interrupted"], record, "r", "owner"), {})

    def test_rpc_mtime_is_checked_before_using_the_measured_value(self):
        entry = deepcopy(STEPS["file-mtimes-after-upload-and-update"]["history"]["rpc"]["ret"][0])
        files = {entry["obj-name"]: {"id": entry["obj-id"], "size": entry["size"], "mtime": None}}
        stamp = entry["mtime"]
        with self.assertRaises(rpc.MatrixError):
            probe.check_directory({"ret": [entry]}, files, [stamp + 1, stamp + 2])
        probe.check_directory({"ret": [entry]}, files, [stamp, stamp])
        self.assertEqual(files[entry["obj-name"]]["mtime"], stamp)
        for change in ({"mtime": stamp + 1}, {"size": 0}, {"obj-id": HEAD}, {"is-locked": 0}):
            with self.assertRaises(rpc.MatrixError):
                probe.check_directory({"ret": [entry | change]}, files, [stamp, stamp + 1])

    def test_request_mask_keeps_unrelated_bytes_and_rejects_duplicate_bindings(self):
        spec = STEPS["capture-head"]["http"]
        previous = None
        for value in ("1", "2"):
            values = {"repo": value * 36, "sync": ("a" if value == "1" else "b") * 40}
            headers, _ = http.request_bytes(spec, values)
            actual = http.normalized_headers(spec, headers, values)
            self.assertIn(b"GET /repo/$repo/commit/HEAD HTTP/1.1", actual)
            self.assertIn(b"Seafile-Repo-Token: $sync\r\n", actual)
            if previous:
                self.assertEqual(previous, actual)
            previous = actual
            with self.assertRaises(rpc.MatrixError):
                http.normalized_headers(spec, headers + values["sync"].encode(), values)
            self.assertNotEqual(actual, http.normalized_headers(spec, headers.replace(b"close", b"keep-alive"), values))

    def test_auxiliary_rpc_retains_order_spacing_and_static_mtimes(self):
        def directory(stamp, compact=False, dynamic=True):
            raw = {"ret": [{"obj-name": "memo.txt", "mtime": stamp}]}
            text = rpc.canonical(raw) if compact else json.dumps(raw)
            return probe.directory_case((text, raw, rpc.expected_decoded(probe.LIST, raw)),
                                        {"memo.txt": {"dynamic": dynamic}})

        def branch(value, compact=False):
            raw = {"ret": [{"name": "master", "repo-id": value * 36, "commit-id": value * 40}]}
            text = rpc.canonical(raw) if compact else json.dumps(raw)
            return probe.branch_case((text, raw, rpc.expected_decoded("seafile_branch_gets", raw)))

        self.assertEqual(directory(STAMP), directory(STAMP + 1))
        self.assertNotEqual(directory(STAMP), directory(STAMP, compact=True))
        self.assertNotEqual(directory(STAMP), directory(STAMP, dynamic=False))
        self.assertEqual(branch("1"), branch("2"))
        self.assertNotEqual(branch("1"), branch("2", compact=True))

    def test_event_order_time_and_commit_checked_before_normalization(self):
        clock = [STAMP, STAMP * 1_000_000_000]
        item = {"msg_type": "repo-update", "repo_id": "library", "commit_id": HEAD}
        empty = ('{"ret": null}', {"ret": None}, {"ret": None})

        def pop(message, stamp, tail):
            raw = {"ret": {"content": json.dumps(message), "ctime": stamp}}
            reply = json.dumps(raw), raw, deepcopy(raw)
            with patch.object(probe, "call", side_effect=[reply, tail or empty, empty]), \
                    patch.object(probe, "clocks", return_value=clock):
                return probe.events(None, {"event": item}, clock, [])

        actual, normalized = pop(item, STAMP, None)
        self.assertEqual(actual[0]["head"], HEAD)
        self.assertNotIn("head", normalized[0])
        with self.assertRaises(rpc.MatrixError):
            pop(item, STAMP - 1, None)
        with self.assertRaises(rpc.MatrixError):
            pop(item | {"commit_id": "b" * 40}, STAMP, None)
        with self.assertRaises(rpc.MatrixError):
            pop(item, STAMP, ("", {"ret": {"extra": True}}, {}))


if __name__ == "__main__":
    unittest.main()
