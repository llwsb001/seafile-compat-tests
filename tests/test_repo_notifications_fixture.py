"""通知必须与每次已发布提交一一对应，允许并发请求先后到达。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest

fixture = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("repo_notifications_fixture.py"))))
RID = "11111111-2222-4333-8444-555555555555"
LEFT, RIGHT = "a" * 40, "b" * 40
EXPECTED = [(RID, LEFT, 10), (RID, RIGHT, 11)]


def event(commit):
    data = {"type": "repo-update", "content": {"repo_id": RID, "commit_id": commit}}
    raw = json.dumps(data, separators=(",", ":")).encode()
    return {"type": "repo-update", "repo_id": RID, "commit_id": commit, "method": "POST", "status": 503,
            "path": "/notify/events", "content_type": "application/json", "user_agent": "Seafile Server",
            "issued": 11, "received": 12, "clock_checked": True, "ttl_seconds": 300, "hs256": True,
            "exp_only": True, "body_sha256": hashlib.sha256(raw).hexdigest(), "compact": True}


def check(events, enabled=True, **extra):
    fixture.check_pushes({"ok": True, "window": [9, 12], "quiet_ms": 300, "events": events, **extra},
                         EXPECTED, enabled, 503)


class NotificationFixture(unittest.TestCase):
    def test_all_published_heads_once_even_when_refused_or_reordered(self):
        left, right = event(LEFT), event(RIGHT)
        check([right, left])
        check([left, right])
        for events in ([left], [left, left], [right, right, left], [left, event("c" * 40)]):
            with self.assertRaises(ValueError):
                check(events)

    def test_disabled_still_observes_the_whole_quiet_period(self):
        check([], False)
        with self.assertRaises(ValueError):
            check([event(LEFT)], False)
        for diff in ({"quiet_ms": 0}, {"ok": False}, {"window": [12, 9]}):
            with self.assertRaises(ValueError):
                check([], False, **diff)

    def test_actual_bytes_window_headers_and_receiver_status(self):
        for key, value in (("body_sha256", "f" * 64), ("issued", 10), ("received", 13),
                           ("ttl_seconds", 72 * 3600), ("compact", False), ("status", 200),
                           ("path", "/events"), ("repo_id", "unknown"), ("hs256", False), ("exp_only", False)):
            with self.subTest(key=key), self.assertRaises(ValueError):
                check([event(LEFT), {**event(RIGHT), key: value}])

    def test_switch_and_capture_are_bound_to_the_individual_server(self):
        sample = SimpleNamespace(web_env={})
        first = fixture.Capture(None, sample, "virtual", "steps")
        self.assertEqual(first.status, 503)
        self.assertEqual(sample.web_env, {"ENABLE_NOTIFICATION_SERVER": "true",
                                         "INNER_NOTIFICATION_SERVER_URL": "http://127.0.0.1:18087/notify"})
        second = fixture.Capture(None, deepcopy(sample), fixture.TRANSFER, "steps")
        self.assertEqual(second.server.web_env["ENABLE_NOTIFICATION_SERVER"], "false")
        self.assertTrue(first.enabled)
        self.assertFalse(second.enabled)
        self.assertEqual(fixture.Capture(None, sample, "virtual", "after_restart").status, 200)
