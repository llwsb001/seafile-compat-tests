"""真实 Seahub 的回调、授权快照、分享业务和停写边界。"""

from contextlib import chdir, nullcontext, redirect_stdout
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
from urllib.parse import quote

if __package__:
    from . import permission_data, seahub_live_download_fixture as fixture, seahub_live_download_probe as probe
else:
    import permission_data
    import seahub_live_download_fixture as fixture
    import seahub_live_download_probe as probe


def wire(case):
    status, alias = case["status"], case["library"]
    reason = {200: "OK", 403: "Forbidden", 404: "Not Found"}[status]
    fields = [f"HTTP/1.1 {status} {reason}"]
    if status == 200:
        body = probe.content(alias)
        scope = "public" if case["method"] == "link" else "private"
        fields.extend([f"ETag: {probe.file_id(alias)}", "Cache-Control: " + scope + ", no-cache",
                       "Content-Disposition: attachment"])
    else:
        body = probe.ERRORS[status]
    fields.append(f"Content-Length: {len(body)}")
    return "\r\n".join(fields).encode() + b"\r\n\r\n" + body


def report(snapshot):
    allowed = 5 if snapshot == "granted" else 2
    cases = probe.expected_cases(snapshot)
    polls = {}
    for row in cases:
        if row["method"] in ("repo", "link"):
            row.update(probe.verify_response(row, wire(row)))
            polls[row["name"]] = 0
            if row["status"] == 200:
                row["stats_sha256"] = "d" * 64
    return {"pid": 7, "peer_pid": 7, "hub_pid": 8, "redis_pid": 9, "backend": "sqlite",
            "client": fixture.share.CLIENT, "client_sha256": fixture.base.web.CLIENT_SHA,
            "port": 8082, "snapshot": snapshot, "python": "3.12.12", "cases": cases, "polls": polls,
            "counts": {"login": 4, "create": 1, "delete": 1, "repo": 5, "link": 2,
                       "allowed": allowed, "denied": 7 - allowed},
            "effects": {"accounts": 4, "credentials": 4, "links": 0, "stats": allowed}}


class LiveDownloadTest(unittest.TestCase):
    def test_permissions_match_frozen_revocations_and_files_are_distinct(self):
        granted, revoked = [probe.expected_cases(s) for s in ("granted", "revoked")]
        changed = [b for a, b in zip(granted, revoked, strict=True) if a != b]
        self.assertEqual(len(granted), 13)
        self.assertEqual({case["status"] for case in changed}, {403})
        actual = {(probe.REPOS[case["library"]], case["actor"] + "@example.test") for case in changed}
        expected = json.loads(permission_data.checked("expected/revoked.json").read_bytes())
        self.assertEqual(actual, {tuple(case["request"][1:]) for case in expected if case["raw"]["ret"] is None})
        self.assertEqual(len({probe.file_id(a) for a in probe.REPOS}), 3)
        for alias in probe.REPOS:
            v1 = fixture.first.v1
            self.assertEqual(probe.file_id(alias), v1.sha1(v1.fs_bytes(v1.file_object(probe.content(alias)))))
        with self.assertRaises(ValueError):
            probe.expected_cases("other")

    def test_seahub_signal_keeps_only_allowlisted_callback_names(self):
        signal = Mock()
        with TemporaryDirectory() as tmp, chdir(tmp), \
                patch.dict(sys.modules, {"django.core.signals": SimpleNamespace(request_started=signal)}):
            probe.observe_callbacks()
            observe = signal.connect.call_args.args[0]
            for path, query in (
                (probe.LINKS + "private-data/", ""),
                (probe.INTERNAL + "repos/" + probe.REPOS["group"] + "/check-access/", ""),
                (probe.INTERNAL + "check-share-link-access/", "type=file"),
                (probe.INTERNAL + "check-share-link-access/", "private-data"),
            ):
                observe(None, {"PATH_INFO": path, "QUERY_STRING": query, "REQUEST_METHOD": "POST"})
            self.assertEqual(Path(probe.CALLBACKS).read_text().splitlines(), ["group", "link", "unknown"])

    def test_login_download_and_anonymous_link_use_loopback_and_keep_credentials_local(self):
        for case in probe.expected_cases("granted"):
            if case["method"] not in ("repo", "link"):
                continue
            with self.subTest(name=case["name"]), patch.object(probe.socket, "create_connection") as connect:
                sock = connect.return_value.__enter__.return_value
                sock.recv.side_effect = [wire(case), b""]
                tokens = {actor: "local-" + actor for actor in probe.ACTORS}
                observed = probe.download("127.0.0.1", case, tokens, "local-link")
                connect.assert_called_once_with(("127.0.0.1", 8082), timeout=20)
                request = sock.sendall.call_args.args[0].decode("ascii")
                if case["method"] == "link":
                    self.assertIn("GET /f/local-link/ HTTP/1.1", request)
                    self.assertNotIn("Authorization", request)
                else:
                    self.assertIn("/files/" + quote(probe.NAME) + "/?op=download", request)
                    self.assertIn("Authorization: Token local-" + case["actor"], request)
                self.assertNotIn("local-", json.dumps(observed))

    def test_wire_checks_include_body_headers_status_and_rejection(self):
        owner, guest = probe.expected_cases("granted")[4:6]
        raw = wire(owner)
        replacements = [(b"200 OK", b"403 Forbidden"), (b"private", b"public"), (b"attachment", b"inline"),
                        (b"ETag: ", b"ETag: bad"), (b"ETag: ", b"etag: bad\r\nETag: "),
                        (b"Content-Length: ", b"Content-Length: 9"), (b"Seahub", b"faulty")]
        for left, right in replacements:
            with self.subTest(field=left), self.assertRaises(ValueError):
                probe.verify_response(owner, raw.replace(left, right))
        denied = wire(guest)
        for modified in (denied.replace(b"denied", b"secret"),
                         denied.replace(b"Content-Length", b"ETag: x\r\nContent-Length")):
            with self.assertRaises(ValueError):
                probe.verify_response(guest, modified)

    def test_link_must_have_matching_database_row_and_file(self):
        rid, link = probe.REPOS["personal"], "a" * 20
        user = "owner@example.test"
        row = (user, rid, probe.PATH, "f", link)
        reply = {"repo_id": rid, "token": link, "path": probe.PATH, "obj_id": probe.file_id("personal"),
                 "is_dir": False, "is_expired": False, "permissions": {"can_download": True},
                 "download_link": "/seafhttp/f/" + link + "/"}
        hub = Mock()
        with patch.object(probe, "shares", return_value=[row]):
            hub.request.return_value = (200, reply, None, None)
            self.assertEqual(probe.create_link(hub, None, "user"), link)
            for mismatch in ({"is_dir": True}, {"is_expired": True}, {"obj_id": probe.file_id("group")},
                             {"path": "/other"}, {"download_link": "/unrelated/"}):
                hub.request.return_value = (200, {**reply, **mismatch}, None, None)
                with self.assertRaises(ValueError):
                    probe.create_link(hub, None, "user")
        hub.request.return_value = (200, reply, None, None)
        with patch.object(probe, "shares", return_value=[]), self.assertRaises(ValueError):
            probe.create_link(hub, None, "user")

    def test_host_verifies_processes_coverage_and_rejects_extra_fields(self):
        for snapshot in ("granted", "revoked"):
            payload = {"pid": 7, "backend": "sqlite", "snapshot": snapshot}
            actual = report(snapshot)
            fixture.verify(payload, actual)
            for k, v in (("peer_pid", 3), ("hub_pid", 7), ("redis_pid", 8), ("port", 8000), ("client_sha256", ""),
                         ("backend", "mysql"), ("counts", {}), ("effects", {}), ("polls", {}),
                         ("cases", actual["cases"][1:])):
                with self.subTest(field=k), self.assertRaises(ValueError):
                    fixture.verify(payload, {**actual, k: v})
            actual["cases"][4]["private"] = "do-not-report"
            with self.assertRaisesRegex(ValueError, "额外字段") as error:
                fixture.verify(payload, actual)
            self.assertNotIn("do-not-report", str(error.exception))

    def test_stopped_database_and_storage_are_checked_after_success(self):
        source = {"snapshot": "granted", "database_sha256": "db", "storage": {"sha256": "objects"}}
        api = Mock(__file__="replay.py")
        server = Mock()
        api.CServer.return_value = nullcontext(server)
        server.run.return_value = report("granted")
        for db, objects in (("changed", "objects"), ("db", "changed")):
            with patch.object(fixture, "identify", return_value={"pid": 7}), \
                    patch.object(fixture.share, "database", side_effect=["db", db]), \
                    patch.object(fixture.data, "storage", side_effect=[source["storage"], {"sha256": objects}]), \
                    self.assertRaisesRegex(ValueError, "改变"):
                fixture.run_copy(api, "sqlite", Path("."), None, source, None, {}, "image")
        self.assertEqual(server.stop_and_export.call_count, 2)
        self.assertEqual(api.CServer.call_args.kwargs, {"web_profile": "hub-root"})

    def test_failure_never_emits_partial_report(self):
        out = io.StringIO()
        api = SimpleNamespace(canonical=json.dumps, file_sha256=lambda _: "binary")
        result = {"programs": {"candidate": "other"}}
        with patch.object(fixture.build, "checked_image", return_value="image"), \
                patch.object(fixture.hub, "baseline", return_value=nullcontext((api, Path("mysql")))) as baseline, \
                patch.object(fixture, "run", side_effect=[result, ValueError("mysql"), result]), redirect_stdout(out):
            with self.assertRaisesRegex(ValueError, "mysql"):
                fixture.main(["--server-repo", "."])
            with self.assertRaisesRegex(ValueError, "产物"):
                fixture.main(["--server-repo", ".", "--candidate", "test", "--backend", "sqlite"])
            self.assertTrue(baseline.call_args.kwargs["live_download"])
            self.assertEqual(out.getvalue(), "")


if __name__ == "__main__":
    unittest.main()
