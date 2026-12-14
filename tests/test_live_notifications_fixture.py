"""拒绝误连、漏发、错误的重订阅证据和不完整的通知窗口。"""

from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import live_notifications_fixture as fixture
else:
    import live_notifications_fixture as fixture

probe = fixture.probe
CONSUMERS = {"desktop_sha256": "e" * 64, "notification_sha256": "d" * 64}
BASE = "a" * 40


def response(phase):
    payload = {"backend": "sqlite", "phase": phase, "pid": 6}
    commits, head = [], BASE
    for index, (name, _, actors) in enumerate(probe.WRITES[phase]):
        head = str(index) * 40
        events = [{"type": "repo-update", "repo_id": probe.REPO, "commit_id": head, "actor": actor}
                  for actor in actors]
        commits.append({"name": name, "head": head, "window": [100 + index, 101 + index],
                        "events": events, "quiet_ms": 500})
    return payload, {**payload, **CONSUMERS, "peer_pid": 6, "notification_pid": 7, "desktop_pid": 8,
                     "core_port": 8082, "notification_port": 8083, "client": fixture.dav.share.CLIENT,
                     "client_sha256": fixture.web.CLIENT_SHA, "python": "3.10.12",
                     "ports": [5000, 5001, 5002] if phase == "first" else [5000, 5001],
                     "issued": {"owner": "a" * 64, "reader": "b" * 64}, "before": BASE, "after": head,
                     "window": [100, 103], "enabled": phase != "restart", "cases": fixture.expected_cases(phase),
                     "commits": commits}


class LiveNotifications(unittest.TestCase):
    def test_cores_clients_processes_and_endpoint_ownership(self):
        for phase in probe.PHASES:
            payload, result = response(phase)
            fixture.verify(payload, result, BASE, CONSUMERS)
            wrong = {"pid": 1, "peer_pid": 7, "desktop_pid": 6, "notification_pid": 8, "ports": [4, 4],
                     "core_port": 8083, "notification_port": 8082, "desktop_sha256": "d" * 64,
                     "notification_sha256": "e" * 64, "client_sha256": "", "client": "other",
                     "python": "3.12", "backend": "mysql", "before": "f" * 40, "after": "f" * 40,
                     "cases": result["cases"][:-1], "enabled": not result["enabled"], "window": [110, 101]}
            wrong.update(extra="private", issued={"owner": "one", "reader": "two"})
            for key, value in wrong.items():
                with self.subTest(phase=phase, key=key), self.assertRaises(ValueError):
                    fixture.verify(payload, {**result, key: value}, BASE, CONSUMERS)

    def test_one_delivery_per_connected_subscriber_and_no_disabled_delivery(self):
        for phase, counts in (("first", [2, 1, 2]), ("restart", [0]), ("handoff", [2]), ("verify", [])):
            payload, result = response(phase)
            self.assertEqual([len(c["events"]) for c in result["commits"]], counts)
            for index, count in enumerate(counts):
                row = result["commits"][index]
                for patch_row in ({"window": [90, 99]}, {"quiet_ms": 499}, {"name": "other"},
                                  {"events": [*row["events"], {"extra": "private"}]}):
                    altered = deepcopy(result)
                    altered["commits"][index].update(patch_row)
                    with self.assertRaises(ValueError) as error:
                        fixture.verify(payload, altered, BASE, CONSUMERS)
                    self.assertNotIn("private", str(error.exception))
                if count:
                    for key in ("actor", "repo_id", "commit_id", "type"):
                        altered = deepcopy(result)
                        altered["commits"][index]["events"][0][key] = "other"
                        with self.assertRaises(ValueError):
                            fixture.verify(payload, altered, BASE, CONSUMERS)
                    altered = deepcopy(result)
                    altered["commits"][index]["events"].pop()
                    with self.assertRaises(ValueError):
                        fixture.verify(payload, altered, BASE, CONSUMERS)

    def test_no_external_network_or_permanent_ccnet_for_sqlite(self):
        api, server = Mock(), Mock(container_id="core")
        for answer in ("host 0", "bridge 0", "none 1"):
            api.docker.return_value = answer
            with self.assertRaises(ValueError), fixture.notification_db(api, server, None, None):
                self.fail("未隔离的网络不能启动通知服务")
        api.docker.return_value = "none 0"
        with TemporaryDirectory() as tmp:
            (Path(tmp) / "ccnet.sql").write_bytes(b"not pinned")
            with self.assertRaises(ValueError), fixture.notification_db(api, server, None, Path(tmp)):
                self.fail("不能加载非锁定安装 SQL")
        api.MySQLSandbox.assert_not_called()

    def test_unique_companion_or_the_matching_core_ccnet(self):
        def copy(mysql):
            processes = []
            for index in range(4):
                key = mysql or f"side-{index}"
                processes.append({"container": f"core-{index}", "notification_db": {
                    "container": "db-" + key, "uuid": key, "dedicated": mysql is None,
                }})
            return {"mysql_uuid": mysql, "processes": processes}

        for backend, mysql in (("mysql", "shared"), ("sqlite", None)):
            instance = copy(mysql)
            fixture.check_dependencies(backend, [instance])
            with self.assertRaises(ValueError):
                fixture.check_dependencies(backend, [instance, instance])
            for key, value in (("dedicated", bool(mysql)), ("uuid", "side-0"), ("container", "core-3")):
                wrong = deepcopy(instance)
                wrong["processes"][-1]["notification_db"][key] = value
                with self.assertRaises(ValueError):
                    fixture.check_dependencies(backend, [wrong])

    def test_sync_values_only_leave_the_probe_as_digests(self):
        rows = {"RepoUserToken": [[1, "repo", "owner", "example"]], "RepoTokenPeerInfo": [[1, None], [2, "example"]]}
        cleaned = probe.token_fingerprints(rows)
        digest = sha256(b"example").hexdigest()
        self.assertEqual(cleaned, {"RepoUserToken": [[1, "repo", "owner", digest]],
                                   "RepoTokenPeerInfo": [[1, None], [2, digest]]})

    def test_stop_on_failed_c_self_comparison_before_candidate(self):
        api = SimpleNamespace(REVISION=fixture.dav.share.REVISION)
        with patch.object(fixture.build, "artifacts", return_value=CONSUMERS), \
                patch.object(fixture.data, "prepare", return_value=(None, {})), \
                patch.object(fixture.data, "storage", return_value={}), \
                patch.object(fixture, "run_copy") as run, \
                patch.object(fixture.cc, "compare", side_effect=ValueError("副本不符")):
            def simulate(*args):
                args[-2]["image"] = "image"
                return {}

            run.side_effect = simulate
            with self.assertRaisesRegex(ValueError, "sqlite C2"):
                fixture.run(api, "sqlite", "image", Mock())
            self.assertEqual(run.call_count, 2)
            self.assertTrue(all(c.args[-3] is None for c in run.call_args_list))

    def test_rejects_using_seed_mysql_instance_before_starting_any_service(self):
        api = Mock()
        api.MySQLSandbox.return_value = nullcontext(Mock())
        with TemporaryDirectory() as tmp, patch.object(fixture.dav.base, "restore", return_value="same"), \
                self.assertRaisesRegex(ValueError, "造数实例"):
            fixture.run_copy(api, "mysql", Path(tmp), b"dump", {"mysql_uuid": "same"}, None, None, {}, CONSUMERS)
        api.CServer.assert_not_called()
