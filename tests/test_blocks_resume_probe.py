"""按块请求、进度与续写的离线回归。原版运行另按两种后端分别对照。"""

from copy import deepcopy
from email.utils import formatdate
from io import BytesIO
import json
from pathlib import Path
import socket
import sys
import unittest
from unittest.mock import call, patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import blocks_resume_http as http
    import blocks_resume_plan as plan
    import blocks_resume_probe as probe
    import read_rpc_matrix as rpc
    from test_multipart_probe import CORS, HEAD, STAMP, wire

PROFILE = plan.plan()
STEPS = {s["name"]: s for phase in plan.PHASES for s in PROFILE[phase]}
UNKNOWN = wire(b'{"error": "No progress found.\n"}', b"400 Bad Request", b"")
DUPLICATE = wire(b'{"error": "Duplicate progress id.\n"}', b"400 Bad Request", b"")
ACK = wire(b'{"success": true}', mime=b"text/plain")
COMMIT = "commit-existing-blocks"
UPDATE = "update-with-existing-block"


def parse(name, data, *, values=None, files=None):
    return http.parse(STEPS[name], data, {"window": [STAMP, STAMP]}, values or {}, HEAD, files or {})


def progress(uploaded, length):
    return wire(f'v7Progress({{"uploaded": {uploaded}, "length": {length}}});'.encode(), cors=b"")


class Inputs(unittest.TestCase):
    def test_v7_frozen_setup_inputs_history_and_positions(self):
        original = plan.cc.frozen("v7/blocks.json", plan.BLOCKS)["profiles"][plan.PROFILE]
        history = plan.cc.frozen("v7/blocks.expected.json", plan.HISTORY)[plan.PROFILE]
        for key in ("snapshot", "management", "symbols"):
            self.assertEqual(PROFILE[key], original[key])
        for phase in ("c_setup", *plan.PHASES):
            frozen = [s for s in PROFILE[phase] if "history" in s]
            self.assertEqual([s["history"] for s in frozen], history[phase])
            self.assertEqual([{k: v for k, v in s.items() if k not in ("history", "writes")}
                              for s in frozen], original[phase])
        self.assertEqual([len(PROFILE[p]) for p in plan.PHASES], [36, 17, 11])
        self.assertEqual((len(STEPS), sum("history" in s for s in STEPS.values())), (64, 39))
        self.assertEqual([s["name"] for s in STEPS.values() if s.get("writes")],
                         [COMMIT, UPDATE, "long-block-list", "finish-upload", "ajax-finish", "update-finish",
                          "c-handoff-finish"])

    def test_block_identity_order_full_content_and_handoff(self):
        self.assertEqual(STEPS[COMMIT]["writes"], [{"name": "blocks.txt", "text": "first block\nsecond block\n",
                                                   "mtime": None}])
        self.assertEqual([s["writes"][0]["text"] for s in STEPS.values() if s.get("writes")][1:],
                         ["first block\n", "second block\nfirst block\n" * 800, "12345678", "ajaxdone", "editdone",
                          "leftrght"])
        self.assertEqual(len(STEPS["long-block-list"]["http"]["multipart"][-1]["text"]), 70400)
        first = STEPS["handoff-first"]["http"]
        self.assertEqual(first["headers"]["Content-Range"], "bytes 0-3/8")
        self.assertEqual(STEPS["c-handoff-offset"]["rpc"], [plan.OFFSET, "$repo", "/handoff.txt", 1695809906])
        self.assertEqual(STEPS["c-handoff-finish"]["http"]["headers"]["Content-Range"], "bytes 4-7/8")
        for name, index, change in (("raw-block-upload-with-repeat", 1, "wrong"), (COMMIT, 2, "24")):
            with self.subTest(name=name), self.assertRaises(ValueError):
                profile = deepcopy(PROFILE)
                step = next(s for s in profile["steps"] if s["name"] == name)
                step["http"]["multipart"][index]["text"] = change
                plan.publications(profile)

    def test_original_multipart_payloads_and_interrupted_prefix(self):
        for name, size, digest in (
            ("raw-block-upload-with-repeat", 415, "ea02c2b2ac738821b1e1d1ded0f9b34b42bb66cd9e905c4d25f4632da2b3c430"),
            (COMMIT, 494, "cf7b96f5cc02d809591ed1cdc6ab16089b2ebedd198828dfa0b55b0edff60b20"),
            (UPDATE, 362, "f0ae26ef77520d71dfc3ad86bf4c9d3175610092fba32b516759843a03f6b7c5"),
            ("first-chunk-new-mtime", 394, "8f8de8e74185273965ec936474832a771f00b383a6b6daef3252b481150c3a96"),
        ):
            _, data = http.form.multipart_body(STEPS[name]["http"]["multipart"])
            self.assertEqual((len(data), http.digest(data)), (size, digest))
        with patch.object(socket, "create_connection") as connect:
            peer = connect.return_value.__enter__.return_value
            peer.makefile.return_value = BytesIO()
            step, values = STEPS["client-interrupts-last-chunk"], {"resume": "synthetic"}
            headers, payload = http.form.request_bytes(step["http"], values)
            case, record = http.exchange(step, values, HEAD, {}, [])
            peer.sendall.assert_called_once_with(headers + payload[:239])
            peer.shutdown.assert_called_once_with(socket.SHUT_WR)
            self.assertTrue(case["historical_match"])
            self.assertEqual((record["sent_bytes"], record["content_length"]), (239, 279))


class Responses(unittest.TestCase):
    def test_block_ack_id_and_missing_block_error_include_exact_json_spacing(self):
        good = wire(b'{"id": "5b80ae5f4697e7a1987e35a33b813d6777f5aa48"}', cors=b"")
        update = wire(b"233a930c8745160f6d5b036a512e17d0351898d9", cors=b"")
        missing = wire(b'{"error": "Out of quota.\n"}', b"443 DERP", b"")
        name = "commit-while-block-is-missing"
        for step, data in ((COMMIT, good), (UPDATE, update), (name, missing),
                           ("raw-second-block-upload", wire(b'"OK"', cors=b""))):
            self.assertTrue(parse(step, data)["historical_match"])
        for step, data in ((name, wire(b'{"error": "Block missing.\n"}', b"443 DERP", b"")),
                           (name, missing.replace(b"\n\"}", b"\\n\"}")), (COMMIT, good.replace(b'": ', b'":')),
                           (COMMIT, good + b"\n"), (COMMIT, good.replace(b"5b80", b"5b81")), (UPDATE, good)):
            with self.subTest(name=step), self.assertRaises(rpc.MatrixError):
                parse(step, data)

    def test_range_routes_have_distinct_error_headers_and_mime(self):
        self.assertTrue(parse("first-chunk-old-mtime", ACK)["historical_match"])
        self.assertEqual(parse("update-first", ACK)["status"], 200)
        short = CORS.replace(b"content-range, content-disposition, ", b"")
        body = b'{"error": "No file uploaded.\n"}'
        self.assertEqual(parse("ajax-update-rejects-range", wire(body, b"400 Bad Request", short))["status"], 400)
        wrong = [("ajax-update-rejects-range", wire(body, b"400 Bad Request")),
                 ("first-chunk-old-mtime", wire(b'{"success": true}')),
                 ("bad-range", wire(b'{"error": "Invalid Seafile-Content-Range"}', b"400 Bad Request")),
                 ("bad-offset-after-restart",
                  wire(b'{"error": "Upload offset is invalid.\n"}', b"400 Bad Request", b""))]
        for name, data in wrong:
            with self.subTest(name=name), self.assertRaises(rpc.MatrixError):
                parse(name, data)

    def test_head_must_match_both_current_branch_and_earlier_capture(self):
        name = "head-unchanged-while-upload-incomplete"
        body = json.dumps({"is_corrupted": 0, "head_commit_id": HEAD}).encode()
        data = wire(body, cors=b"", mime=b"text/plain")
        self.assertTrue(parse(name, data, values={"before_resume": HEAD})["historical_match"])
        with self.assertRaises(rpc.MatrixError):
            parse(name, data, values={"before_resume": "b" * 40})
        with self.assertRaises(rpc.MatrixError):
            parse(name, data.replace(HEAD.encode(), b"b" * 40), values={"before_resume": HEAD})

    def test_download_checks_object_bytes_etag_and_clock(self):
        oid = "324b735348c43ec7349ac7e2a368cf0cb9553efc"
        values, files = {"handoff_file": oid}, {"handoff.txt": {"id": oid, "text": "leftrght"}}
        data = (f"HTTP/1.1 200 OK\r\nETag: {oid}\r\nLast-Modified: {formatdate(STAMP, usegmt=True)}\r\n"
                "Cache-Control: max-age=3600\r\nAccess-Control-Allow-Origin: *\r\n"
                "Content-Type: text/plain; charset=gbk\r\n"
                "Content-Length: 8\r\nX-Content-Type-Options: nosniff\r\nConnection: close\r\n"
                "Content-Disposition: attachment;filename*=utf-8''handoff.txt;filename=\"handoff.txt\"\r\n\r\n"
                "leftrght").encode()
        name = "download-handoff-file"
        self.assertEqual(parse(name, data, values=values, files=files)["size"], 8)
        for bad in (data.replace(b"left", b"lefx"), data.replace(oid.encode(), HEAD.encode()),
                    data.replace(b"handoff.txt", b"another.txt"),
                    data.replace(formatdate(STAMP, usegmt=True).encode(), formatdate(STAMP - 1, usegmt=True).encode())):
            with self.assertRaises(rpc.MatrixError):
                parse(name, bad, values=values, files=files)


class Progress(unittest.TestCase):
    def test_frozen_halfway_poll_then_resume_and_clear(self):
        step, values, polls = STEPS["first-chunk-new-mtime"], {"resume": "synthetic"}, []
        headers, payload = http.form.request_bytes(step["http"], values)
        with patch.object(socket, "create_connection") as connect, \
                patch.object(http.form, "fetch", side_effect=[(b"", UNKNOWN), (b"", progress(197, 394))]):
            peer = connect.return_value.__enter__.return_value
            peer.makefile.return_value = BytesIO(ACK)
            case, record = http.exchange(step, values, HEAD, {}, polls)
            self.assertEqual(peer.sendall.call_args_list, [call(headers + payload[:197]), call(payload[197:])])
            self.assertEqual(case["progress"][0]["uploaded"], 197)
            self.assertTrue(case["historical_match"])
            self.assertEqual(record["sent_bytes"], 394)
        with patch.object(http.form, "fetch", side_effect=[(b"", progress(394, 394)), (b"", UNKNOWN)]):
            closed, _ = http.exchange(STEPS["completed-upload-progress-is-cleared"], {"v7-live": [394, 394]},
                                      HEAD, {}, polls)
        self.assertTrue(closed["historical_match"])
        self.assertEqual([p["status"] for p in polls], [400, 200])

    def test_duplicate_progress_preserves_original_counter_through_interruption(self):
        step, values = STEPS["progress-interrupted"], {"resume": "synthetic"}
        headers, body = http.form.request_bytes(step["http"], values)
        length, split, end = len(body), len(body) // 2, len(body) * 3 // 4
        first = (b"", progress(split, length))
        replies = [first, (body, DUPLICATE), first, (b"", progress(end, length))]
        with patch.object(socket, "create_connection") as connect, \
                patch.object(http.form, "fetch", side_effect=replies):
            peer = connect.return_value.__enter__.return_value
            peer.makefile.return_value = BytesIO()
            case, record = http.exchange(step, values, HEAD, {}, [])
            self.assertEqual(peer.sendall.call_args_list, [call(headers + body[:split]), call(body[split:end])])
            peer.shutdown.assert_called_once_with(socket.SHUT_WR)
            self.assertEqual([p["status"] for p in case["progress"]], [200, 400, 200, 200])
            self.assertEqual([p.get("uploaded") for p in case["progress"]], [split, None, split, end])
            self.assertEqual(record["progress"][1]["request_raw"], http.digest(headers + body))
            self.assertNotEqual(case["progress"][1]["request_raw"], record["progress"][1]["request_raw"])
            self.assertEqual(case["sent_bytes"], end)
            self.assertNotIn("synthetic", rpc.canonical([case, record]))
        for bad in (UNKNOWN, progress(split - 1, length), progress(split + 1, length),
                    progress(split, length + 1), first[1].replace(b"v7Progress", b"v7progress")):
            with patch.object(http.form, "fetch", return_value=(b"", bad)), self.assertRaises(rpc.MatrixError):
                http.query_active("v7-interrupted", length, split, [], [], split)

    def test_silent_options_distinguishes_close_bytes_and_short_wait(self):
        step = STEPS["options-update-blks-api"]
        with patch.object(socket, "create_connection") as connect:
            peer = connect.return_value.__enter__.return_value
            peer.recv.side_effect = TimeoutError
            with patch.object(http.time, "monotonic_ns", side_effect=[10, 20, 1_000_000_020, 1_000_000_050]):
                case, record = http.exchange(step, {}, HEAD, {}, [])
                self.assertEqual(record["observation_ns"], 1_000_000_040)
                self.assertNotIn("observation_ns", case)
                self.assertTrue(case["silent"])
                self.assertIsNone(case["status"])
            with patch.object(http.time, "monotonic_ns", side_effect=[0, 0, 999_999_999]), \
                    self.assertRaises(rpc.MatrixError):
                http.exchange(step, {}, HEAD, {}, [])
            peer.recv.side_effect = [b"", b"H", b""]
            for _ in range(2):
                with self.assertRaises(rpc.MatrixError):
                    http.exchange(step, {}, HEAD, {}, [])
            peer.recv.side_effect = [b"HTTP/1.1 405 Method Not Allowed\r\nContent-Length: 0\r\nConnection: close\r\n\r\n", b""]
            case, _ = http.exchange(step, {}, HEAD, {}, [])
            self.assertTrue(case["silent"])
            self.assertIsNone(case["status"])


class Observations(unittest.TestCase):
    def test_offset_accepts_only_final_size_before_cleanup(self):
        session = probe.Session(None, {"symbols": {"repo": "library"}, "head": HEAD, "files": {},
                                       "masks": {}, "previous": {}}, {})

        def reply(value):
            return json.dumps({"ret": value}), {"ret": value}, {"ret": value}

        name = "offset-cleared-after-success"
        with patch.object(probe, "call", side_effect=[reply(8), reply(0)]):
            case = session.rpc(STEPS[name])
            self.assertTrue(case["historical_match"])
            self.assertEqual(session.out["polls"][name][0]["offset"], 8)
        for key, bad in ((name, 4), (name, False), ("offset-resets-on-mtime-change", 8), ("c-handoff-offset", 0)):
            with patch.object(probe, "call", return_value=reply(bad)), self.assertRaises(rpc.MatrixError):
                session.rpc(STEPS[key])

    def test_raw_upload_uses_form_length_and_finished_range_uses_whole_file_size(self):
        def events(name):
            record = {"head": HEAD, "content_length": 415, "files": {"handoff.txt": {"size": 8}}}
            return probe.event_plan(STEPS[name], record, "repo", "owner")

        self.assertEqual(events("raw-block-upload-with-repeat")["stats"]["bytes"], 415)
        self.assertEqual(events("download-handoff-file")["stats"]["msg_type"], "web-file-download")
        for name in (COMMIT, UPDATE, "update-finish"):
            self.assertEqual(events(name).keys(), {"event"})
        for name in ("first-chunk-new-mtime", "ajax-update-rejects-range", "progress-interrupted",
                     "options-upload-raw-blks-api", "bad-offset-after-restart"):
            self.assertEqual(events(name), {})
        for name in ("finish-upload", "ajax-finish", "c-handoff-finish"):
            self.assertEqual(events(name)["stats"]["bytes"], 8)

    def test_same_second_dynamic_mtimes_leave_static_entry_and_wire_spacing_unchanged(self):
        def observed(stamp, fixed=STAMP, compact=False):
            raw = {"ret": [{"obj-name": "z", "mtime": stamp}, {"obj-name": "b", "mtime": fixed},
                           {"obj-name": "a", "mtime": stamp}]}
            result = rpc.canonical(raw) if compact else json.dumps(raw), raw, rpc.expected_decoded(probe.form.LIST, raw)
            return probe.directory_case(result, {"z": {"dynamic": True}, "b": {}, "a": {"dynamic": True}})
        self.assertEqual(observed(STAMP), observed(STAMP + 1))
        self.assertNotEqual(observed(STAMP), observed(STAMP, STAMP + 1))
        self.assertNotEqual(observed(STAMP), observed(STAMP, compact=True))

    def test_only_cluster_shared_files_may_remain(self):
        shared = probe.TEMP / "cluster-shared/part"
        with patch.object(probe.form, "temporary_files", return_value=[shared]):
            self.assertTrue(probe.clean())
        for extra in (probe.TEMP / "other", probe.TEMP.parent / "tmpfiles/x", shared / "nested"):
            with patch.object(probe.form, "temporary_files", return_value=[shared, extra]):
                self.assertFalse(probe.clean())


if __name__ == "__main__":
    unittest.main()
