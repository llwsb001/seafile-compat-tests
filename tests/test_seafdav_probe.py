"""核对真实 SeafDAV 探针的请求顺序、落盘分支、回环身份和失败路径。"""

from hashlib import sha256
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

if __package__:
    from . import seafdav_probe as probe
else:
    import seafdav_probe as probe


ROOT = "/seafdav/"
LIBRARY = ROOT + "personal-d0e8d3/"
FILE = LIBRARY + "%E6%8A%A5%E8%A1%A8.txt"
BEFORE, AFTER = "a" * 40, "b" * 40


def listing(*entries):
    def item(href, directory):
        kind = "<collection/>" if directory else ""
        return (f"<response><href>{href}</href><propstat><prop><resourcetype>{kind}</resourcetype></prop>"
                "<status>HTTP/1.1 200 OK</status></propstat></response>")

    return ('<multistatus xmlns="DAV:">' + "".join(item(*e) for e in entries) + "</multistatus>").encode()


LIBRARIES = listing((ROOT, True), (LIBRARY, True), *((ROOT + name + "/", True) for name in (
    "public-0abbbe", "private-2526f1", "priority-8c8db9", "origin-f22077",
    "near-39462f", "groups-2dc717", "docs-daa1e7", "ancestor-596d65",
)))
FILES = listing((LIBRARY, True), (FILE, False))


def scenario(phase):
    current = probe.content(phase)
    steps = [("PROPFIND", ROOT, "owner", None, 207, LIBRARIES, BEFORE)]
    if phase == "first":
        steps.append(("PUT", FILE, "owner", current, 201, b"", AFTER))
    elif phase != "verify":
        previous = probe.content("first" if phase == "restart" else "restart")
        steps += [("GET", FILE, "owner", None, 200, previous, BEFORE),
                  ("PUT", FILE, "owner", current, 204, b"", AFTER)]
    head = BEFORE if phase == "verify" else AFTER
    steps += [("PROPFIND", LIBRARY, "owner", None, 207, FILES, head),
              ("GET", FILE, "owner", None, 200, current, head),
              ("GET", FILE, "reader", None, 200, current, head)]
    if phase != "verify":
        steps += [("PUT", FILE, "reader", b"denied", 403, b"private-response", AFTER),
                  ("GET", FILE, "owner", None, 200, current, AFTER)]
    return steps


class SeafDAVProbeTest(unittest.TestCase):
    def replay(self, phase, steps):
        client = MagicMock()
        client.get_repo.side_effect = [
            SimpleNamespace(id=probe.REPO, name="personal", head_cmmt_id=head)
            for head in [BEFORE, *(s[6] for s in steps)]
        ]
        replies = [s[4] if isinstance(s[4], Exception) else s[4:6] for s in steps]
        with patch.object(probe, "request", side_effect=replies) as request:
            report = probe.replay(phase, client)
        self.assertEqual([c.args for c in request.call_args_list], [s[:4] for s in steps])
        self.assertEqual([c.args for c in client.get_repo.call_args_list], [(probe.REPO,)] * (1 + len(steps)))
        return report

    def test_restart_handoff_and_final_readback(self):
        self.assertEqual(probe.PHASES, ("first", "restart", "handoff", "verify"))
        self.assertEqual(len({probe.content(p) for p in probe.PHASES}), 3)
        self.assertEqual(probe.content("handoff"), probe.content("verify"))
        for phase in probe.PHASES:
            with self.subTest(phase=phase):
                steps = scenario(phase)
                report = self.replay(phase, steps)
                self.assertEqual((report["before"], report["after"]), (BEFORE, steps[-1][6]))
                self.assertLessEqual(*report["window"])
                for case, step in zip(report["cases"], steps, strict=True):
                    self.assertEqual((case["method"], case["actor"], case["status"]), (step[0], step[2], step[4]))
                    if case["method"] == "GET":
                        self.assertEqual(case["size"], len(step[5]))
                        self.assertEqual(case["body_sha256"], sha256(step[5]).hexdigest())
                for value in ("private-response", "@example.test", "password", probe.content(phase).decode().strip()):
                    self.assertNotIn(value, json.dumps(report))
        with self.assertRaises(probe.ProbeError):
            probe.expected_cases("other")

    def test_fail_closed_on_wrong_status_content_or_branch(self):
        first = scenario("first")
        for index, name, status, raw, head in (
            (0, "libraries", 207, b"private-response", BEFORE),
            (1, "create", 204, b"", AFTER),
            (1, "create", 201, b"", BEFORE),
            (2, "listing", 207, LIBRARIES, AFTER),
            (3, "owner-read", 200, b"x" * len(first[3][5]), AFTER),
            (4, "reader-read", 200, b"", AFTER),
            (5, "reader-denied", 204, b"private-response", AFTER),
            (5, "reader-denied", 403, b"private-response", BEFORE),
            (6, "after-denied", 200, b"denied", AFTER),
            (6, "after-denied", OSError("private-response"), b"", AFTER),
        ):
            steps = first.copy()
            steps[index] = (*steps[index][:4], status, raw, head)
            with self.subTest(name=name), self.assertRaisesRegex(probe.ProbeError, name) as error:
                self.replay("first", steps)
            self.assertNotIn("private-response", str(error.exception))

    def test_multistatus_requires_the_expected_dav_resources(self):
        for path, raw in (
            (ROOT, listing((ROOT, True), (LIBRARY, True))),
            (ROOT, LIBRARIES.replace(b"near-39462f", b"other-39462f")),
            (ROOT, LIBRARIES.replace(b"<collection/>", b"", 1)),
            (ROOT, LIBRARIES.replace(b"</multistatus>", listing((ROOT + "extra/", True)).split(b">", 1)[1])),
            (LIBRARY, FILES.replace(b"DAV:", b"other")),
            (LIBRARY, FILES.replace(b"200 OK", b"404 Not Found")),
            (LIBRARY, listing((LIBRARY, True), (FILE, False), (FILE, False))),
            (LIBRARY, listing((LIBRARY, True), (FILE, True))),
            (LIBRARY, listing((LIBRARY, True), (FILE, False), (LIBRARY + "other", False))),
        ):
            with self.subTest(path=path), self.assertRaises(probe.ProbeError):
                probe.check_listing(raw, path)

    def test_loopback_requests_have_bounded_responses_and_do_not_follow_redirects(self):
        for method in ("PROPFIND", "GET", "PUT"):
            with self.subTest(method=method), patch.object(probe, "HTTPConnection") as connection:
                client = connection.return_value
                response = client.getresponse.return_value.__enter__.return_value
                response.read.return_value = b""
                response.status = 302
                path = ROOT if method == "PROPFIND" else FILE
                self.assertEqual(probe.request(method, path, "owner"), (302, b""))
                connection.assert_called_once_with("127.0.0.1", 8080, timeout=10)
                client.request.assert_called_once()
                _, _, body, headers = client.request.call_args.args
                self.assertTrue(headers["Authorization"].startswith("Basic "))
                if method == "PROPFIND":
                    self.assertEqual(headers["Depth"], "1")
                    self.assertIn(b"resourcetype", body)
                if method == "PUT":
                    self.assertEqual(headers["Content-Type"], "application/octet-stream")
                client.close.assert_called_once()
                response.read.assert_called_once_with(65537)
                response.read.return_value = b"x" * 65537
                with self.assertRaises(probe.ProbeError):
                    probe.request(method, path, "owner")

    def test_confirm_core_socket_and_listener_before_starting_dav(self):
        identity, rpc, hub = MagicMock(), MagicMock(), MagicMock()
        identity.listeners.return_value = False
        payload = {"pid": 13, "backend": "sqlite", "phase": "first"}
        modules = {"c_identity": identity, "read_rpc_matrix": rpc, "seahub_probe": hub}
        env = {"SEAFILE_CENTRAL_CONF_DIR": probe.CONF, "SEAFILE_DATA_DIR": probe.DATA,
               "CCNET_CONF_DIR": "/tmp/seaf/ccnet"}
        with patch.dict(sys.modules, modules), patch.dict(probe.os.environ, env), \
                patch.object(sys, "executable", probe.PYTHON), patch.object(sys, "version_info", (3, 10, 12)), \
                patch.object(probe.configparser.ConfigParser, "read", autospec=True,
                             side_effect=lambda cfg, _: cfg.read_string("[database]\ntype=sqlite")):
            with self.assertRaisesRegex(probe.ProbeError, "后端"):
                probe.run(dict(payload, backend="mysql"))
            with self.assertRaisesRegex(probe.ProbeError, "监听"):
                probe.run(payload)
            identity.listeners.assert_called_once_with(Path("/proc/13"), "/tmp/seaf/seafile-data/seafile.sock", 8082)
            rpc.client_for.assert_not_called()
            identity.listeners.return_value = True
            rpc.client_for.return_value.check_permission.side_effect = ["rw", "rw"]
            with self.assertRaisesRegex(probe.ProbeError, "权限"):
                probe.run(payload)
            hub.child.assert_not_called()

    def test_dav_checks_all_three_object_paths_before_serving(self):
        seafobj = SimpleNamespace(__file__="/opt/consumer/seafobj/seafobj/__init__.py")
        service = SimpleNamespace(seafile_pipe_path=probe.PIPE, USE_GO_FILESERVER=False)
        settings = SimpleNamespace(__file__="/opt/consumer/seahub/seahub/settings.py")
        cli = MagicMock(__file__="/opt/consumer/seafdav/wsgidav/server/server_cli.py")
        cli._init_config.return_value = (None, {})
        modules = {"seafobj": seafobj, "seafile": SimpleNamespace(rpcclient=SimpleNamespace(__file__=probe.CLIENT)),
                   "seahub": SimpleNamespace(settings=settings), "seaserv": SimpleNamespace(service=service),
                   "wsgidav.server": SimpleNamespace(server_cli=cli)}
        for name, directory in (("commit_mgr", "commits"), ("fs_mgr", "fs"), ("block_mgr", "blocks")):
            store = SimpleNamespace(obj_dir=probe.DATA + "/storage/" + directory)
            setattr(seafobj, name, SimpleNamespace(obj_store=store))
        with patch.dict(sys.modules, modules), patch.object(sys, "argv"), \
                patch.object(Path, "resolve", autospec=True, side_effect=lambda p: p):
            for manager in (seafobj.commit_mgr, seafobj.fs_mgr, seafobj.block_mgr):
                with patch.object(manager.obj_store, "obj_dir", "/other"), \
                        self.assertRaisesRegex(probe.ProbeError, "对象目录"):
                    probe.serve()
            cli._run_gunicorn.assert_not_called()
            probe.serve()
            _, config, server = cli._run_gunicorn.call_args.args
            self.assertEqual(server, "gunicorn")
            self.assertIs(config["server_args"]["post_request"], probe.post_request)

    def test_worker_observes_only_the_core_unix_socket(self):
        handles = []
        for family, path in ((2, None), (1, "/other.sock"), (1, probe.PIPE)):
            sock = MagicMock()
            sock.__enter__.return_value = sock
            sock.family = family
            sock.getpeername.return_value = path
            handles.append(sock)
        handles[-1].getsockopt.return_value = probe.struct.pack("=3i", 13, 0, 0)
        sockets = MagicMock(AF_UNIX=1)
        sockets.socket.side_effect = handles
        directory = MagicMock()
        directory.iterdir.return_value = [SimpleNamespace(name=str(i), is_socket=lambda: True) for i in range(3)]
        with TemporaryDirectory() as tmp:
            output = Path(tmp) / "workers.jsonl"
            paths = {"/proc/self/fd": directory, "workers.jsonl": output}
            with patch.object(probe, "Path", side_effect=paths.__getitem__), patch.object(probe, "socket", sockets), \
                    patch.object(probe.os, "dup", side_effect=[8, 9, 10]):
                probe.post_request(None, None, {"private-request": True}, None)
            self.assertEqual(json.loads(output.read_text()), [probe.os.getppid(), probe.os.getpid(), [13]])
        self.assertEqual([c.kwargs["fileno"] for c in sockets.socket.call_args_list], [8, 9, 10])
        for handle in handles:
            handle.__exit__.assert_called_once()
        handles[-1].getsockopt.assert_called_once_with(sockets.SOL_SOCKET, sockets.SO_PEERCRED, 12)

    def test_worker_must_be_the_same_child_and_retain_the_expected_rpc_peer(self):
        with TemporaryDirectory() as tmp:
            workspace = Path(tmp)
            path = workspace / "workers.jsonl"
            row = [11, 12, [13]]
            path.write_text((json.dumps(row) + "\n") * 2)
            self.assertEqual(probe.check_workers(workspace, 11, 13, 2), 12)
            for bad in ([10, 12, [13]], [11, 14, [13]], [11, 12, []], [11, 12, [15]], [11, 12, [13, 13]]):
                path.write_text(json.dumps(row) + "\n" + json.dumps(bad) + "\n")
                with self.subTest(bad=bad), self.assertRaises(probe.ProbeError):
                    probe.check_workers(workspace, 11, 13, 2)
            with patch.object(probe.time, "monotonic", side_effect=[0, 6]), \
                    self.assertRaisesRegex(probe.ProbeError, "缺少"):
                probe.check_workers(workspace, 11, 13, 3)


if __name__ == "__main__":
    unittest.main()
