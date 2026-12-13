"""昵称回调的真实视图透传、合成资料、身份和子进程边界。"""

from contextlib import chdir, nullcontext, redirect_stdout
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import conflict_nickname_probe as probe, seahub_probe as hub
else:
    import conflict_nickname_probe as probe
    import seahub_probe as hub


def identity():
    return {"backend": "sqlite", "pid": 5, "peer_pid": 5, "hub_pid": 6, "redis_pid": 7,
            "client": hub.CLIENT, "client_sha256": probe.CLIENT_SHA256, "python": "3.12.12"}


def request():
    return SimpleNamespace(path=probe.ROUTE, method="POST", body=json.dumps({"user_id_list": [probe.OWNER]}).encode(),
                           META={"REMOTE_ADDR": hub.HOST, "QUERY_STRING": "", "HTTP_AUTHORIZATION": "private"})


def response():
    user = {"email": probe.OWNER, "name": probe.NICKNAME, "contact_email": "private"}
    return SimpleNamespace(status_code=200, content=json.dumps({"user_list": [user]}).encode())


class NicknameTest(unittest.TestCase):
    def test_seed_profile_is_read_back_before_serving(self):
        settings = SimpleNamespace(MIDDLEWARE=["existing"])
        profile = Mock()
        profile.objects.get.return_value.nickname = "林 青"
        with patch.dict(sys.modules, {"seahub.profile.models": SimpleNamespace(Profile=profile)}):
            probe.configure(settings)
            profile.objects.add_or_update.assert_called_once_with("owner@example.test", nickname="林 青")
            profile.objects.get.assert_called_once_with(user="owner@example.test")
            self.assertEqual(settings.MIDDLEWARE, ["conflict_nickname_probe.observe", "existing"])
            profile.objects.get.return_value.nickname = "other"
            with self.assertRaisesRegex(ValueError, "落库"):
                probe.configure(settings)

    def test_only_the_target_view_is_observed_and_all_responses_are_returned_unchanged(self):
        get_response = Mock(return_value=response())
        observe = probe.observe(get_response)
        with TemporaryDirectory() as tmp, chdir(tmp):
            self.assertIs(observe(SimpleNamespace(path="/api2/ping/")), get_response.return_value)
            self.assertFalse(Path(probe.LOG).exists())
            req = request()
            self.assertIs(observe(req), get_response.return_value)
            get_response.assert_called_with(req)
            row = json.loads(Path(probe.LOG).read_text())
            self.assertEqual(probe.check_callbacks([row]), {"calls": 1, "method": "POST", "status": 200,
                                                           "actor": "owner", "name_matches": True})
            for entries in ([], [row, row], [dict(row, name_matches=1)], [dict(row, status=200.0)],
                            [dict(row, extra="private")]):
                with self.assertRaises(ValueError):
                    probe.check_callbacks(entries)

    def test_unexpected_request_or_response_fails_without_recording_raw_fields(self):
        bad_meta = [{"META": {**request().META, key: "private"}} for key in ("REMOTE_ADDR", "QUERY_STRING")]
        bad_inputs = [{"method": "private"}, {"body": b"private"}, {"body": b'{"user_id_list":["private"]}'},
                      {"body": json.dumps({"user_id_list": [probe.OWNER, "private"]})}, *bad_meta]
        user = {"email": probe.OWNER, "name": probe.NICKNAME}
        bad_outputs = [{"status_code": 403}, {"content": b"private"},
                       *({"content": json.dumps({"user_list": users})}
                         for users in ([], [user, user], [dict(user, name="private")], [dict(user, email="private")]))]
        pairs = [(change, {}) for change in bad_inputs] + [({}, change) for change in bad_outputs]
        with TemporaryDirectory() as tmp, chdir(tmp):
            for change_in, change_out in pairs:
                req, reply = request(), response()
                vars(req).update(change_in)
                vars(reply).update(change_out)
                self.assertIs(probe.observe(lambda _: reply)(req), reply)
            lines = Path(probe.LOG).read_text().splitlines()
            self.assertEqual(len(lines), len(pairs))
            for line in lines:
                with self.assertRaises(ValueError) as error:
                    probe.check_callbacks([json.loads(line)])
                for text in ("private", "@example.test", probe.NICKNAME):
                    self.assertNotIn(text, str(error.exception) + str(json.loads(line)))

    def test_identity_requires_bound_core_distinct_processes_and_original_client(self):
        probe.check_identity(identity(), 5, "sqlite")
        for key, bad in (("pid", 4), ("peer_pid", 6), ("hub_pid", 5), ("redis_pid", 6), ("redis_pid", True),
                         ("client_sha256", ""), ("backend", "mysql"), ("python", "3.12.13"),
                         ("client", "/other"), ("unexpected", "private")):
            with self.subTest(key=key), self.assertRaises(ValueError) as error:
                probe.check_identity({**identity(), key: bad}, 5, "sqlite")
            self.assertNotIn("private", str(error.exception))

    def test_host_keeps_sync_runner_available_and_stops_seahub_on_errors(self):
        server = SimpleNamespace(container_id="box", evidence={"pid": 5})
        api = Mock(__file__="/test/replay.py")
        with patch.object(probe.select, "select", return_value=([1], [], [])), \
                patch.object(probe.subprocess, "Popen") as launch:
            proc = launch.return_value
            proc.stdout.readline.return_value = json.dumps(identity()).encode()
            proc.communicate.return_value = (json.dumps([probe.EXPECTED]).encode(), None)
            proc.returncode = 0
            with probe.Capture(api, server, "sqlite") as capture:
                self.assertIsNone(capture.result)
            self.assertEqual(capture.result, {**identity(), **probe.EXPECTED, "calls": 1})
            self.assertEqual({call.args[2] for call in api.docker.call_args_list}, {
                "box:/tmp/" + name + ".py" for name in
                ("conflict_nickname_probe", "seahub_probe", "read_rpc_matrix", "c_identity")})
            self.assertIn(hub.PYTHON, launch.call_args.args[0])
            self.assertEqual(launch.call_args.kwargs["stderr"], subprocess.DEVNULL)
            proc.communicate.assert_called_once_with(b"finish\n", timeout=20)
            with self.assertRaisesRegex(RuntimeError, "回放失败"):
                with probe.Capture(api, server, "sqlite"):
                    raise RuntimeError("回放失败")
            proc.communicate.assert_called_with(b"", timeout=20)
            proc.stdout.readline.return_value = json.dumps(dict(identity(), peer_pid=8)).encode()
            with self.assertRaisesRegex(ValueError, "核心"):
                probe.Capture(api, server, "sqlite").start()
            self.assertEqual(proc.communicate.call_count, 3)
            proc.stdout.readline.return_value = b"private"
            with self.assertRaisesRegex(ValueError, "报告") as error:
                probe.Capture(api, server, "sqlite").start()
            self.assertNotIn("private", str(error.exception))

    def test_container_checks_socket_and_counts_only_callbacks_after_readiness(self):
        with TemporaryDirectory() as tmp, chdir(tmp):
            client = Path(tmp) / "rpcclient.py"
            client.write_bytes(b"synthetic")
            local = SimpleNamespace(DATA=hub.DATA, CLIENT=client, session=Mock())
            core = SimpleNamespace(listeners=Mock(return_value=False))
            local.session.return_value = nullcontext((identity(), Path(tmp) / "seahub.db"))
            output = io.StringIO()

            def finish():
                self.assertEqual(len(output.getvalue().splitlines()), 1)
                probe.observe(lambda _: response())(request())
                return "finish\n"

            with patch.dict(sys.modules, {"c_identity": core, "seahub_probe": local}), \
                    patch.dict(probe.os.environ, SITE_ROOT="/"), \
                    patch.object(probe, "CLIENT_SHA256", hashlib.sha256(client.read_bytes()).hexdigest()), \
                    patch.object(probe.select, "select", return_value=([1], [], [])), \
                    patch.object(sys, "stdin", Mock(readline=finish)), redirect_stdout(output):
                with self.assertRaisesRegex(ValueError, "监听"):
                    probe.capture(5, "sqlite")
                local.session.assert_not_called()
                core.listeners.assert_called_once_with(Path("/proc/5"), Path(hub.DATA) / "seafile.sock", 8082)
                core.listeners.return_value = True
                probe.capture(5, "sqlite")
                startup, callbacks = map(json.loads, output.getvalue().splitlines())
                self.assertEqual(startup, identity())
                self.assertEqual(callbacks, [probe.EXPECTED])
                with self.assertRaisesRegex(ValueError, "回放前"):
                    probe.capture(5, "sqlite")

    def test_existing_replays_keep_their_own_observer_and_snapshot(self):
        live = SimpleNamespace(replay=Mock(return_value={"mode": "download"}))
        payload = {"pid": 5, "backend": "sqlite", "snapshot": "granted"}
        with patch.dict(sys.modules, {"seahub_live_download_probe": live}), \
                patch.object(hub, "session", return_value=nullcontext((identity(), "db"))) as session, \
                patch.object(hub, "replay", return_value={"mode": "directory"}) as replay:
            self.assertEqual(hub.run(payload), {**identity(), "mode": "directory", "snapshot": "granted"})
            session.assert_called_once_with(5, "sqlite", observer="")
            replay.assert_called_once_with("granted", "db")
            self.assertEqual(hub.run(payload, live_download=True)["mode"], "download")
            self.assertIn("observe_callbacks()", session.call_args.kwargs["observer"])
            live.replay.assert_called_once_with("granted", "db")


if __name__ == "__main__":
    unittest.main()
