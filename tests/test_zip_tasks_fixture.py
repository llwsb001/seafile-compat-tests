"""独立检查冻结输入、归档字节、动态时间、状态与下载事件的校验边界。"""

from copy import deepcopy
from io import BytesIO
import json
import struct
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile, ZipInfo

if __package__:
    from . import read_rpc_matrix as rpc, zip_tasks_fixture as fixture
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe, zip_tasks_archive as archive
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe, zip_tasks_archive=archive):
            from . import web_access_probe
            with patch.dict(sys.modules, web_access_probe=web_access_probe):
                from . import zip_tasks_probe as probe
else:
    import read_rpc_matrix as rpc
    import zip_tasks_fixture as fixture
    import zip_tasks_archive as archive
    import zip_tasks_probe as probe


STAMP = 1764000000
API = SimpleNamespace(digest=lambda value: rpc.sha(rpc.canonical(value)))


def sample(timestamp, *, mode=0o100644, comment=b""):
    result = BytesIO()
    with ZipFile(result, mode="w") as writer:
        info = ZipInfo("file.txt", time.localtime(timestamp)[:6])
        info.external_attr = mode << 16
        info.extra = struct.pack("<HHBI", 0x5455, 5, 1, timestamp)
        writer.writestr(info, b"fixture")
        writer.comment = comment
    return result.getvalue()


class FixtureTests(unittest.TestCase):
    def test_frozen_v7_zip_steps_are_preserved(self):
        profiles = fixture.plan()
        frozen = fixture.cc.frozen("v7/zip.json", fixture.ZIP)["profiles"]
        self.assertEqual(profiles.keys(), fixture.CONFIG.keys())
        self.assertEqual(len(profiles["internal"]["steps"]), 88)
        self.assertEqual(sum(len(s.get(p, [])) for s in profiles.values() for p in fixture.PHASES), 150)
        for key, spec in frozen.items():
            name = "internal" if key == fixture.BROWSER else key
            wanted = spec["steps"][:21] if name == "internal" else spec["steps"]
            steps = [s for s in profiles[name]["steps"] if s["name"] in {t["name"] for t in wanted}]
            self.assertEqual(steps, wanted)
        for name in ("internal", "lifecycle"):
            ops = {step["rpc"][3] for step in profiles[name]["steps"] if step.get("capture")}
            self.assertEqual(ops, {"download-dir", "download-dir-link", "download-multi", "download-multi-link"})
        for backend in ("sqlite", "mysql"):
            self.assertEqual(fixture.config(backend, "zip-encrypted"), fixture.config(backend, "internal"))
            self.assertTrue(fixture.config(backend, "zip-windows-encoding").endswith("[zip]\nwindows_encoding=GBK\n"))

    def test_progress_requires_observed_lease_and_queue_states(self):
        by_name = {s["name"]: s for s in fixture.plan()["internal"]["steps"]}
        for name, zipped, total, canceled in (("worker4-blocked", 1, 3, 0), ("sixth-waiting", 0, 1, 0),
                                               ("in-flight-canceled", 2, 3, 1), ("queued-ready", 1, 1, 0)):
            value = {"zipped": zipped, "total": total, "failed": 0, "canceled": canceled, "failed_reason": ""}
            fixture.verify_progress(by_name[name], probe.progress(json.dumps(value)))
            with self.assertRaises(ValueError):
                fixture.verify_progress(by_name[name], {**value, "zipped": zipped + 1})
        with self.assertRaises(ValueError):
            probe.progress(json.dumps({**value, "failed": False}))
        with self.assertRaises(ValueError):
            fixture.verify_progress(by_name["in-flight-removed"], value)

    def test_no_early_success_on_failure_or_missing_response(self):
        step = fixture.plan()["zip-size-limit"]["steps"][1]
        with self.assertRaises(ValueError):
            fixture.verify_progress(step, None)
        wrong = {"zipped": 0, "total": 1, "failed": 1, "canceled": 0, "failed_reason": "internal error"}
        with self.assertRaises(ValueError):
            fixture.verify_progress(step, wrong)
        with self.assertRaises(ValueError):
            fixture.check_trace(API, {"steps": [step]}, {"cases": []})

    def test_token_alias_only_for_comparison_and_no_secret_in_cases(self):
        spec = fixture.plan()["internal"]
        payload = {"symbols": {**spec["symbols"], "root": "b" * 40}, "previous": None}
        session = probe.Session(None, payload, {})
        token = str(uuid4())
        response = {"ret": token}
        with patch.object(probe.web, "call", return_value=(json.dumps(response), response, response)):
            case = session.rpc(spec["steps"][0])
        self.assertEqual(session.out["issued"], {"token": rpc.sha(token)})
        self.assertEqual(case["request"], API.digest(spec["steps"][0]["rpc"]))
        self.assertNotIn(token, json.dumps([session.out, case]))

    def test_event_timing_bytes_user_and_channel(self):
        repo = str(uuid4())
        expected = {"msg_type": "link-file-download", "user_name": "owner@example.test", "repo_id": repo, "bytes": 751}
        raw = {"ret": {"ctime": STAMP, "content": json.dumps(expected)}}
        response = json.dumps(raw), raw, deepcopy(raw)
        for wrong in ({**expected, "bytes": 752}, {**expected, "msg_type": "web-file-download"}):
            with self.assertRaises(ValueError):
                probe.normalize_event(deepcopy(response), wrong, (STAMP, STAMP), repo)
        with self.assertRaises(ValueError):
            probe.normalize_event(deepcopy(response), expected, (STAMP + 1, STAMP + 2), repo)
        text, _, _ = probe.normalize_event(response, expected, (STAMP, STAMP), repo)
        self.assertNotIn(repo, text)
        self.assertNotIn(str(STAMP), text)


class ArchiveTests(unittest.TestCase):
    @staticmethod
    def inspect(body, name="file.txt", content=b"fixture"):
        return archive.inspect_archive(body, [(name, content)], "utf-8", (STAMP, STAMP + 3))

    def test_keep_all_bytes_except_verified_timestamps(self):
        before, after = sample(STAMP), sample(STAMP + 3)
        self.assertNotEqual(before, after)
        body, rows, stamp = self.inspect(before)
        self.assertEqual((body, rows), self.inspect(after)[:2])
        self.assertEqual(stamp, STAMP)
        self.assertNotEqual(body, self.inspect(sample(STAMP, comment=b"changed"))[0])
        tampered = bytearray(before)
        tampered[10] ^= 1
        with self.assertRaisesRegex(ValueError, "DOS"):
            self.inspect(tampered)
        with self.assertRaisesRegex(ValueError, "窗口"):
            self.inspect(sample(STAMP + 4))

    def test_reject_wrong_name_mode_or_payload(self):
        for body, name, content in ((sample(STAMP), "file.TXT", b"fixture"),
                                     (sample(STAMP, mode=0o100600), "file.txt", b"fixture"),
                                     (sample(STAMP), "file.txt", b"changed")):
            with self.assertRaises(ValueError):
                self.inspect(body, name, content)

    def test_order_duplicate_basenames_and_distinct_contents(self):
        inputs = archive.bodies(fixture.plan()["internal"]["inputs"])
        entries = archive.entries("multi", inputs)
        self.assertEqual([name for name, _ in entries], ["空/", "报告.txt", "same.txt", "same (1).txt"])
        self.assertEqual([data for _, data in entries[-2:]], [inputs["content_b"], inputs["content_a"]])
        self.assertEqual(len(archive.stream_data()), 262145)

    def test_only_the_actual_clock_samples_bound_the_window(self):
        precise_ns = (STAMP + 1) * 1_000_000_000 + 200_000
        with patch.object(probe, "C_TIME", return_value=STAMP), patch.object(probe.time, "time_ns", return_value=precise_ns):
            start = probe.clocks()
        self.assertEqual(probe.window(start, start), [STAMP, STAMP + 1])
        aligned = [STAMP + 1, precise_ns]
        self.assertEqual(probe.window(aligned, aligned), [STAMP + 1, STAMP + 1])

    def test_date_header_and_both_download_filenames_are_checked(self):
        date = time.strftime("%Y-%m-%d", time.localtime(STAMP))
        date_header = time.strftime("%a, %d %b %Y %T GMT", time.gmtime(STAMP))
        head = (f"HTTP/1.1 200 OK\r\nLast-Modified: {date_header}\r\nContent-Disposition: attachment;"
                f"filename*=utf-8''documents-export-{date}.zip;filename=\"documents-export-{date}.zip\"").encode()
        status, rows, normalized, modified = archive.headers(head, (STAMP, STAMP), True)
        self.assertEqual(modified, STAMP)
        self.assertEqual(status, 200)
        self.assertEqual(rows[0], ["Last-Modified", "<http-date>"])
        self.assertEqual(normalized.count(b"<date>"), 2)
        with self.assertRaises(ValueError):
            archive.headers(head.replace(date.encode(), b"1999-01-01", 1), (STAMP, STAMP), True)
        with self.assertRaises(ValueError):
            archive.headers(head, (STAMP - 1, STAMP - 1), True)
