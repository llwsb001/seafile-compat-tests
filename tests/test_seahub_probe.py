"""独立检查 Seahub 请求、v2 预期、失败路径和进程清理。"""

from contextlib import closing
import json
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlsplit

if __package__:
    from . import permission_data, seahub_probe as probe
else:
    import permission_data
    import seahub_probe as probe


def responses(snapshot):
    replies = {}
    for case in probe.expected_cases(snapshot):
        actor = case["actor"]
        if case["method"] == "login":
            replies[case["name"]] = (200, {"token": token(actor)}, None, None)
        elif case["method"] == "account":
            replies[case["name"]] = (200, {"email": actor + "@example.test", "is_staff": actor == "owner",
                                           "total": -2, "usage": 0, "space_usage": "0%",
                                           "extra": "private-response"}, None, None)
        elif case["status"] == 403:
            replies[case["name"]] = (403, {"error_msg": "Permission denied."}, None, None)
        else:
            replies[case["name"]] = (200, case["entries"], case["oid"], case["dir_perm"])
    return replies


def token(actor):
    return str(probe.ACTORS.index(actor) + 1) * 40


class SeahubProbeTest(unittest.TestCase):
    def test_frozen_shares_and_revocations(self):
        def by_name(snapshot):
            cases = probe.expected_cases(snapshot)
            self.assertEqual(len(cases), 20)
            self.assertEqual(len({case["name"] for case in cases}), 20)
            return {case["name"]: case for case in cases}

        before, after = by_name("granted"), by_name("revoked")
        self.assertEqual({key for key in before if before[key] != after[key]},
                         {"reader-personal", "member-group", "member-ancestor"})
        for case in json.loads(permission_data.checked("expected/revoked.json").read_bytes()):
            _, repo, user = case["request"]
            row, = [item for item in after.values() if item.get("repo") == repo]
            self.assertEqual(row["actor"] + "@example.test", user)
            self.assertEqual(row.get("dir_perm"), case["raw"]["ret"])
        self.assertEqual(after["reader-virtual"]["oid"], before["owner-docs"]["oid"])
        self.assertEqual(after["reader-virtual"]["entries"][0]["permission"], "r")
        self.assertEqual([row["name"] for row in before["owner-root"]["entries"]], ["docs", "docset"])
        with self.assertRaises(probe.ProbeError):
            probe.expected_cases("unknown")

    def test_bound_identity_request_paths_counts_and_redaction(self):
        for snapshot, allowed in (("granted", 9), ("revoked", 6)):
            with self.subTest(snapshot=snapshot):
                expected = probe.expected_cases(snapshot)
                with patch.object(probe, "accounts", side_effect=[[], self.users()]), \
                        patch.object(probe, "request", side_effect=responses(snapshot).values()) as request:
                    report = probe.replay(snapshot, None)
                self.assertEqual(report["cases"], expected)
                self.assertEqual(report["counts"], {"login": 4, "account": 4, "directory": 12,
                                                     "allowed": allowed, "denied": 12 - allowed})
                self.assertEqual(report["effects"], {"accounts": 4, "credentials": 4})
                for call, case in zip(request.call_args_list, expected, strict=True):
                    actor = case["actor"]
                    path = urlsplit(call.args[0])
                    if case["method"] == "login":
                        self.assertEqual(path.path, "/api2/auth-token/")
                        self.assertEqual(call.kwargs["fields"]["username"], actor + "@example.test")
                    else:
                        self.assertEqual(call.kwargs["token"], token(actor))
                        if case["method"] == "account":
                            self.assertEqual(path.path, "/api2/account/info/")
                        else:
                            self.assertEqual(path.path, f"/api2/repos/{case['repo']}/dir/")
                            self.assertEqual(parse_qs(path.query), {"p": [case["path"]]})
                for field in ("password", "private-response", "@example.test", *map(token, probe.ACTORS)):
                    self.assertNotIn(field, json.dumps(report))

    @staticmethod
    def users():
        return sorted(actor + "@example.test" for actor in probe.ACTORS)

    def test_mismatches_fail_without_printing_the_raw_reply(self):
        valid = responses("granted")
        _, entries, oid, perm = valid["owner-root"]
        bad = [
            ("login-owner", (200, {"token": "private-response"}, None, None)),
            ("login-reader", valid["login-owner"]),
            ("account-owner", valid["account-reader"]),
            ("account-owner", (200, dict(valid["account-owner"][1], total=0), None, None)),
            ("account-reader", (200, dict(valid["account-reader"][1], usage=False), None, None)),
            ("account-guest", (200, dict(valid["account-guest"][1], space_usage="1%"), None, None)),
            ("account-reader", (200, {"email": "reader@example.test", "is_staff": True}, None, None)),
            ("owner-root", (200, entries[::-1], oid, perm)),
            ("owner-root", (200, entries, probe.EMPTY, perm)),
            ("owner-root", (200, entries, oid, "r")),
            ("owner-root", (200, [dict(row, mtime=0) for row in entries], oid, perm)),
            ("owner-root", (200, [dict(row, permission="r") for row in entries], oid, perm)),
            ("reader-origin", (403, {"error_msg": "private-response"}, None, None)),
            ("reader-origin", (403, {"error_msg": "Permission denied."}, oid, perm)),
            ("reader-origin", (401, {"error_msg": "Permission denied."}, None, None)),
            ("reader-origin", valid["guest-root"]),
            ("reader-personal", RuntimeError("private-response")),
        ]
        for name, replacement in bad:
            replies = {**valid, name: replacement}
            with self.subTest(name=name), patch.object(probe, "accounts", return_value=[]), \
                    patch.object(probe, "request", side_effect=replies.values()), \
                    self.assertRaisesRegex(probe.ProbeError, name) as error:
                probe.replay("granted", None)
            self.assertNotIn("private-response", str(error.exception))

    def test_rejects_preexisting_incomplete_or_device_credentials(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "seahub.db"
            with closing(sqlite3.connect(path)) as db:
                db.executescript("CREATE TABLE api2_token(user TEXT); CREATE TABLE api2_tokenv2(user TEXT);")
                with patch.object(probe, "request", side_effect=responses("granted").values()), \
                        self.assertRaisesRegex(probe.ProbeError, "登录记录"):
                    probe.replay("granted", path)
                db.execute("INSERT INTO api2_token VALUES ('other@example.test')")
                db.commit()
                with self.assertRaisesRegex(probe.ProbeError, "已有登录记录"):
                    probe.replay("granted", path)
                db.execute("INSERT INTO api2_tokenv2 VALUES ('other@example.test')")
                db.commit()
                with self.assertRaisesRegex(probe.ProbeError, "设备凭据"):
                    probe.accounts(path)

    def test_local_request_never_follows_a_redirect(self):
        with patch.object(probe, "HTTPConnection") as connection:
            client = connection.return_value
            response = client.getresponse.return_value.__enter__.return_value
            response.headers.get_content_type.return_value = "application/json"
            response.read.return_value = b"{}"
            response.status = 302
            self.assertEqual(probe.request("/api2/account/info/", token=token("reader"))[0], 302)
            connection.assert_called_once_with("127.0.0.1", 8000, timeout=10)
            client.request.assert_called_once()
            self.assertEqual(client.request.call_args.args[3]["Authorization"], "Token " + token("reader"))
            client.close.assert_called_once()

    def test_child_failure_still_reaps_only_the_started_process(self):
        child = MagicMock()
        child.poll.return_value = None
        child.wait.side_effect = [subprocess.TimeoutExpired("child", 5), 0]
        with patch.object(probe.subprocess, "Popen") as popen:
            popen.return_value.__enter__.return_value = child
            with self.assertRaisesRegex(RuntimeError, "failure"):
                with probe.child(["test-child"], Path("/tmp"), {}):
                    raise RuntimeError("failure")
            self.assertEqual(popen.call_args.kwargs["stdout"], subprocess.DEVNULL)
            self.assertEqual(popen.call_args.kwargs["stderr"], subprocess.DEVNULL)
        child.terminate.assert_called_once()
        child.kill.assert_called_once()
        self.assertEqual(child.wait.call_count, 2)


if __name__ == "__main__":
    unittest.main()
