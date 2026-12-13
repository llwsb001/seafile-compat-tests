"""用隔离的合成请求核对通知字节、时钟、计数和控制通道。"""

from base64 import urlsafe_b64encode
import hashlib
import hmac
from io import BytesIO
import json
import os
import secrets
import socket
from tempfile import TemporaryDirectory
from threading import Thread
import time
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import repo_notifications_probe as probe
else:
    import repo_notifications_probe as probe


KEY = secrets.token_hex(32)
ENV = {"JWT_PRIVATE_KEY": KEY, "ENABLE_NOTIFICATION_SERVER": "true",
       "INNER_NOTIFICATION_SERVER_URL": "http://127.0.0.1:18087/notify"}
REPO = "abcdef12-1234-5678-9abc-def123456789"
COMMIT = "1234abcd" * 5
BODY = ('{"type":"repo-update","content":{"repo_id":"%s","commit_id":"%s"}}' % (REPO, COMMIT)).encode()
BEGIN = {"action": "begin", "enabled": True, "status": 200}
EMPTY = {"action": "end", "expect": 0}
FINISH = {"action": "finish"}


def signed(payload=b'{"exp":1300}', header=b'{"alg":"HS256","typ":"JWT"}', key=KEY):
    def encode(raw):
        return urlsafe_b64encode(raw).rstrip(b"=")

    value = encode(header) + b"." + encode(payload)
    return b"Token " + value + b"." + encode(hmac.digest(key.encode(), value, "sha256"))


def post(auth=None, body=BODY):
    return (b"POST /notify/events HTTP/1.1\r\nHost: 127.0.0.1:18087\r\nAccept: */*\r\n"
            b"Authorization: " + (auth or signed()) + b"\r\nUser-Agent: Seafile Server\r\n"
            b"Content-Type: application/json\r\nContent-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body)


class NotificationsProbeTest(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(os.environ, ENV))
        self.enterContext(patch.object(probe, "clocks", return_value=(999, 1000)))

    def test_signed_push_is_tied_to_clock_and_raw_text(self):
        event = probe.read_event(BytesIO(post()), KEY.encode(), 999, 503)
        self.assertEqual(event, {
            "type": "repo-update", "repo_id": REPO, "commit_id": COMMIT, "status": 503,
            "method": "POST", "path": "/notify/events", "user_agent": "Seafile Server",
            "content_type": "application/json", "body_sha256": hashlib.sha256(BODY).hexdigest(),
            "compact": True, "hs256": True, "exp_only": True, "ttl_seconds": 300,
            "clock_checked": True, "issued": 1000, "received": 1000,
        })
        self.assertEqual(probe.verify_auth(signed(b'{"exp":1299}'), KEY.encode(), 999, 1000), 999)
        with self.assertRaises(probe.ProbeError):
            probe.verify_auth(signed(), KEY.encode(), 999, 1300)

    def test_wrong_signature_claims_encoding_and_validity(self):
        invalid = [
            signed(key=secrets.token_hex(32)), signed().replace(b"Token ", b"Bearer "), signed() + b"=",
            signed(header=b'{"alg":"HS512","typ":"JWT"}'), signed(header=b'{"alg":"HS256"}'),
            signed(b'{"exp":1298}'), signed(b'{"exp":1301}'), signed(b'{"exp":260200}'),
            signed(b'{"exp":1300.0}'), signed(b'{"exp":1300,"exp":1300}'),
            signed(b'{"is_internal":true,"exp":1300}'), signed(b'{"repo_id":"client","exp":1300}'),
        ]
        for index, auth in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(probe.ProbeError):
                probe.read_event(BytesIO(post(auth)), KEY.encode(), 999, 200)

    def test_method_target_headers_length_and_exact_body(self):
        raw = post()
        invalid = [
            raw.replace(b"POST", b"PUT"), raw.replace(b"/notify/events", b"/events"),
            raw.replace(b"/notify/events", b"/notify/events?begin"), raw.replace(b"18087", b"18088"),
            raw.replace(b"Seafile Server", b"Other"), raw.replace(b"application/json", b"text/plain"),
            raw.replace(b"Accept: */*", b"Cookie: omitted"),
            raw.replace(b"Accept:", b"Authorization: duplicate\r\nAccept:"),
            raw.replace(b"Content-Length:", b"content-length: 1\r\nContent-Length:"),
            raw[:-1], post(body=BODY + b"\n"), post(body=BODY.replace(b":", b": ")),
            post(body=BODY.replace(b"repo-update", b"other")),
            post(body=BODY.replace(COMMIT.encode(), b"0" * 39)), post(body=BODY.replace(REPO.encode(), b"short")),
            post(body=json.dumps(json.loads(BODY), sort_keys=True, separators=(",", ":")).encode()),
        ]
        for index, wire in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(probe.ProbeError):
                probe.read_event(BytesIO(wire), KEY.encode(), 999, 200)

    def test_environment_and_sequence(self):
        for name, value in (("ENABLE_NOTIFICATION_SERVER", "1"), ("JWT_PRIVATE_KEY", "short"),
                            ("INNER_NOTIFICATION_SERVER_URL", "http://127.0.0.1:18087")):
            with self.subTest(name=name), patch.dict(os.environ, {name: value}), self.assertRaises(probe.ProbeError):
                probe.Receiver(None)
        receiver = probe.Receiver(None)
        for request in (EMPTY, dict(BEGIN, enabled=False), dict(BEGIN, status=201), dict(BEGIN, enabled=1)):
            with self.assertRaises(probe.ProbeError):
                receiver.command(request)
        receiver.command(BEGIN)
        for request in (BEGIN, FINISH, dict(EMPTY, expect=False), dict(EMPTY, expect=-1)):
            with self.assertRaises(probe.ProbeError):
                receiver.command(request)

    def test_silence_waits_even_when_disabled_and_missing_or_extra_pushes_fail(self):
        with patch.dict(os.environ, {"ENABLE_NOTIFICATION_SERVER": "false"}):
            disabled = probe.Receiver(None)
        disabled.command(dict(BEGIN, enabled=False))
        with patch.object(probe, "select", return_value=([], [], [])) as observe:
            self.assertEqual(disabled.command(EMPTY)["events"], [])
            self.assertEqual(observe.call_args.args[-1], .3)
            receiver = probe.Receiver(None)
            receiver.command(BEGIN)
            with self.assertRaisesRegex(probe.ProbeError, "超时"):
                receiver.command(dict(EMPTY, expect=1))
            receiver.events = [{}, {}]
            with self.assertRaisesRegex(probe.ProbeError, "多发"):
                receiver.command(dict(EMPTY, expect=1))

    def test_bad_or_late_push_is_never_discarded_or_printed(self):
        for action in (BEGIN, EMPTY, FINISH):
            listener = Mock()
            receiver = probe.Receiver(listener)
            server, client = socket.socketpair()
            with self.subTest(action=action["action"]), server, client:
                listener.accept.return_value = server, None
                if action == EMPTY:
                    receiver.command(BEGIN)
                    client.sendall(post(auth=b"Token " + KEY.encode()))
                else:
                    client.sendall(post())
                receiver.receive()
                with self.assertRaises(probe.ProbeError) as error:
                    receiver.command(action)
                self.assertFalse(any(value in str(error.exception) for value in (KEY, signed().decode(), "Token ")))

    def test_disabled_receiver_rejects_even_a_valid_push(self):
        listener = Mock()
        with patch.dict(os.environ, {"ENABLE_NOTIFICATION_SERVER": "false"}):
            receiver = probe.Receiver(listener)
        receiver.command(dict(BEGIN, enabled=False))
        server, client = socket.socketpair()
        with server, client:
            listener.accept.return_value = server, None
            client.sendall(post())
            receiver.receive()
            with self.assertRaisesRegex(probe.ProbeError, "已禁用"):
                receiver.command(EMPTY)

    def test_end_waits_for_both_sends_and_checks_each_independently(self):
        for valid in (True, False):
            listener = Mock()
            receiver = probe.Receiver(listener)
            receiver.command(BEGIN)
            s1, c1 = socket.socketpair()
            s2, c2 = socket.socketpair()
            ready = ([listener], [], [])
            with self.subTest(valid=valid), s1, c1, s2, c2, \
                    patch.object(probe, "select", side_effect=[ready, ready, ([], [], [])]):
                listener.accept.side_effect = [(s1, None), (s2, None)]
                c1.sendall(post())
                auth = signed(b'{"exp":1299}', key=KEY if valid else secrets.token_hex(32))
                c2.sendall(post(auth, BODY.replace(COMMIT.encode(), b"b" * 40)))
                if valid:
                    events = receiver.command(dict(EMPTY, expect=2))["events"]
                    self.assertEqual({e["commit_id"]: e["issued"] for e in events}, {COMMIT: 1000, "b" * 40: 999})
                    for client in (c1, c2):
                        self.assertTrue(client.recv(1024).startswith(b"HTTP/1.1 200 OK\r\n"))
                else:
                    with self.assertRaisesRegex(probe.ProbeError, "签名"):
                        receiver.command(dict(EMPTY, expect=2))

    def test_extra_push_in_quiet_interval_and_retry_after_503_are_failures(self):
        for expect in (0, 1):
            listener = Mock()
            receiver = probe.Receiver(listener)
            receiver.command(dict(BEGIN, status=503))
            receiver.events = [{}] * expect
            server, client = socket.socketpair()
            with self.subTest(expect=expect), server, client, \
                    patch.object(probe, "select", return_value=([listener], [], [])):
                listener.accept.return_value = server, None
                client.sendall(post())
                with self.assertRaisesRegex(probe.ProbeError, "静默期"):
                    receiver.command(dict(EMPTY, expect=expect))

    def test_real_control_is_separate_and_503_is_observed_once(self):
        with TemporaryDirectory() as temporary, patch.object(probe, "CONTROL", temporary + "/control"), \
                socket.create_server(("127.0.0.1", 0)) as listener, \
                patch.object(socket, "create_server", return_value=listener) as bind, \
                patch.object(probe, "QUIET_MS", 20):
            thread = Thread(target=probe.listen, daemon=True)
            thread.start()
            self.assertEqual(probe.run(dict(BEGIN, status=503)), {"ok": True, "enabled": True, "status": 503})
            bind.assert_called_once_with(("127.0.0.1", 18087))
            with socket.create_connection(listener.getsockname(), timeout=2) as client:
                client.sendall(post())
                with client.makefile("rb") as stream:
                    self.assertEqual(stream.readline(), b"HTTP/1.1 503 Service Unavailable\r\n")
            result = probe.run(dict(EMPTY, expect=1))
            self.assertEqual(result["window"], [999, 1000])
            self.assertEqual([event["status"] for event in result["events"]], [503])
            self.assertFalse(any(value in json.dumps(result) for value in (KEY, signed().decode(), "Authorization")))
            self.assertTrue(probe.run(BEGIN)["ok"])
            started = time.monotonic()
            self.assertEqual(probe.run(EMPTY)["events"], [])
            self.assertGreaterEqual(time.monotonic() - started, .02)
            self.assertEqual(probe.run(FINISH), {"ok": True})
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertFalse(os.path.exists(probe.CONTROL))


if __name__ == "__main__":
    unittest.main()
