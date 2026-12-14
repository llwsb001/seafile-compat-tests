"""双桌面不能靠监听、单机目录或只收到通知通过。"""

from copy import deepcopy
from pathlib import Path
import runpy
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import two_client_fixture as fixture
else:
    import two_client_fixture as fixture

probe = fixture.probe
CONFLICT = "left (SFConflict reader@example.test 2026-12-14-04-32-06).txt"
DENIED = "f" * 40
START = "0" * 40
ARTIFACTS = {"desktop_sha256": "a" * 64, "notification_sha256": "b" * 64}


def events():
    prior = START
    phases = {"first": [], "handoff": []}
    for i, (name, pair) in enumerate(fixture.expected_trees(CONFLICT).items()):
        head = f"{i:040x}" if name in ("publish-left", "merge", "update-left", "conflict", "live", "continue") else prior
        master = prior if name in ("publish-left", "update-left", "continue") else head
        local = DENIED if name in ("deny", "read-back", "continue") else master
        phase = "first" if i < 10 else "handoff"
        phases[phase].append({
            "name": name, "head": head,
            "branches": {"owner": {"local": head, "master": head}, "reader": {"local": local, "master": master}},
            "trees": {"owner": probe.manifest(pair[0]), "reader": probe.manifest(pair[1])},
        })
        prior = head
    return {key: {"events": rows, "phase": key, "before": rows[0]["head"], "after": rows[-1]["head"]}
            for key, rows in phases.items()}


def transfers(phase, actor):
    rows = []
    def add(method, route, status=200):
        rows.append([40000 + len(rows), method, route, status])

    def download(count):
        for route in ("download", "commit", "fs-id-list"):
            add("GET", route)
        if count:
            add("POST", "pack-fs")
        for _ in range(count):
            add("GET", "block")

    def upload():
        for route in ("upload", "quota-check"):
            add("GET", route)
        add("PUT", "commit")
        for route in ("check-fs", "recv-fs", "check-blocks"):
            add("POST", route)
        add("PUT", "block")
        add("PUT", "commit/HEAD")

    if phase == "first":
        add("GET", "protocol-version")
        add("GET", "commit/HEAD")
        download(0)
    for route in ("protocol-version", "ping", "jwt-token"):
        add("GET", route)
    if phase == "first":
        upload()
        download(1)
        upload()
        download(1 if actor == "owner" else 2)
        if actor == "owner":
            upload()
        else:
            download(1)
    elif actor == "owner":
        download(1)
    if actor == "reader":
        add("GET", "upload", 403)
        if phase == "handoff":
            add("GET", "upload", 403)
    return rows


def response(phase):
    payload = {"phase": phase, "pid": 4, "backend": "sqlite"}
    desktops = {}
    for i, actor in enumerate(probe.ACTORS):
        links = [{"port": 41001 + i, "subscriptions": 1, "updates": ["a" * 40]}]
        if phase == "first":
            links.insert(0, {"port": 42001 + i, "subscriptions": 1, "updates": []})
        desktops[actor] = {"device": probe.device(actor), "root": str(probe.ROOT / actor),
                           "port": 18081 + i, "pid": 20 + i, "sha256": ARTIFACTS["desktop_sha256"],
                           "links": links, "requests": transfers(phase, actor)}
    return payload, {**payload, "peer_pid": 4, "notification_pid": 7, "client": fixture.dav.share.CLIENT,
                     "client_sha256": fixture.web.CLIENT_SHA, "notification_sha256": ARTIFACTS["notification_sha256"],
                     "python": "3.10.12", "before": START, "after": "a" * 40, "window": [100, 200],
                     "desktops": desktops, "events": [],
                     "issued": {"owner": "a" * 64, "reader": "b" * 64}}


class TwoClients(unittest.TestCase):
    def test_process_service_device_and_websocket_ownership(self):
        for phase in ("first", "handoff"):
            payload, good = response(phase)
            fixture.verify(payload, good, ARTIFACTS)
            for field in ("pid", "device", "port", "root"):
                bad = deepcopy(good)
                bad["desktops"]["reader"][field] = good["desktops"]["owner"][field]
                with self.subTest(field=field), self.assertRaises(ValueError):
                    fixture.verify(payload, bad, ARTIFACTS)
            for key, value in (("subscriptions", 0), ("updates", []), ("updates", ["b" * 40]),
                               ("subscriptions", 2), ("port", 0)):
                bad = deepcopy(good)
                bad["desktops"]["owner"]["links"][-1][key] = value
                with self.assertRaises(ValueError):
                    fixture.verify(payload, bad, ARTIFACTS)
            for key, value in (("peer_pid", 20), ("notification_pid", 21), ("client_sha256", ""),
                               ("issued", {"owner": "a" * 64, "reader": "a" * 64})):
                with self.assertRaises(ValueError):
                    fixture.verify(payload, {**good, key: value}, ARTIFACTS)
        payload, bad = response("first")
        bad["desktops"]["reader"]["links"].pop(0)
        with self.assertRaises(ValueError):
            fixture.verify(payload, bad, ARTIFACTS)

    def test_actual_upload_download_and_denial_required(self):
        for phase in ("first", "handoff"):
            for actor in probe.ACTORS:
                requests = transfers(phase, actor)
                first = phase == "first"
                fixture.check_requests(requests, actor, first)
                for i, request in enumerate(requests):
                    if request[1:3] == ["GET", "commit/HEAD"]:
                        continue
                    with self.subTest(phase=phase, actor=actor, route=request[2]), self.assertRaises(ValueError):
                        fixture.check_requests(requests[:i] + requests[i + 1:], actor, first)
                for row in ([40000, "GET", "jwt-token", 403], [40001, "PUT", "commit/HEAD", 200],
                            [40002, "GET", "commit/HEAD", 500], [40003, "GET", "block", 200]):
                    with self.assertRaises(ValueError):
                        fixture.check_requests(requests + [row], actor, first)

    def test_diverged_then_merged_then_only_owner_advances(self):
        phases = events()
        initial, conflict, denied = fixture.check_events(phases["first"], START, None, None)
        self.assertEqual((len(initial), conflict, denied), (10, CONFLICT, DENIED))
        before = phases["first"]["after"]
        after, _, _ = fixture.check_events(phases["handoff"], before, conflict, denied)
        self.assertEqual(len(after), 2)
        self.assertNotIn(CONFLICT, str(initial + after))
        for phase, good in phases.items():
            for i, event in enumerate(good["events"]):
                for actor in probe.ACTORS:
                    bad = deepcopy(good)
                    bad["events"][i]["trees"][actor]["unexpected"] = "0" * 64
                    with self.subTest(name=event["name"], actor=actor), self.assertRaises(ValueError):
                        fixture.check_events(bad, good["before"], conflict, denied)
                    bad = deepcopy(good)
                    bad["events"][i]["branches"][actor]["master"] = DENIED
                    with self.assertRaises(ValueError):
                        fixture.check_events(bad, good["before"], conflict, denied)
        bad = deepcopy(phases["handoff"])
        bad["events"][-1]["trees"]["reader"] = bad["events"][-1]["trees"]["owner"]
        with self.assertRaises(ValueError):
            fixture.check_events(bad, before, conflict, denied)

    def test_offline_commit_can_only_advance_to_the_actual_merge_parent(self):
        result = events()["first"]
        second = "d" * 40
        pending = {"concurrent": {"reader": second}, "update-left": {"reader": second}}
        fixture.check_events(result, START, None, None, pending=pending)
        result["events"][5]["branches"]["reader"]["local"] = second
        fixture.check_events(result, START, None, None, pending=pending)
        result["events"][4]["branches"]["reader"]["local"] = second
        fixture.check_events(result, START, None, None, pending=pending)
        for other in (result["events"][3]["head"], "e" * 40):
            result["events"][5]["branches"]["reader"]["local"] = other
            with self.assertRaises(ValueError):
                fixture.check_events(result, START, None, None, pending=pending)

    def test_relay_only_links_the_local_services_and_cleans_urls(self):
        with patch.dict(sys.modules, {"live_notifications_probe": fixture.live.probe}):
            route = runpy.run_path(str(Path(__file__).with_name("two_client_relay.py")))["route"]
        self.assertEqual(route("/notification"), (8083, "/", "ws"))
        path = "/seafhttp/repo/" + probe.REPO + "/commit/" + "1" * 40 + "?ignored=example"
        self.assertEqual(route(path), (8082, path[9:], "commit"))
        for invalid in ("https://example.invalid/notification", "/seafhttp/repo/other/commit/HEAD",
                        "/notification/events", "/seafhttp/other", "/repo"):
            with self.assertRaises(ValueError):
                route(invalid)

    def test_c_self_comparison_fails_before_candidate(self):
        api = SimpleNamespace(REVISION=fixture.dav.share.REVISION)
        with patch.object(fixture.build, "artifacts", return_value=ARTIFACTS), \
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

    def test_reject_seed_database(self):
        from contextlib import nullcontext
        api = Mock()
        api.MySQLSandbox.return_value = nullcontext(Mock())
        with TemporaryDirectory() as tmp, patch.object(fixture.dav.base, "restore", return_value="same"), \
                self.assertRaisesRegex(ValueError, "造数实例"):
            fixture.run_copy(api, "mysql", Path(tmp), b"dump", {"mysql_uuid": "same"}, None, None, {}, ARTIFACTS)
        api.CServer.assert_not_called()

    def test_peer_rows_share_removal_and_mysql_gc_counters(self):
        repo = fixture.REPO
        now = 12345
        result = {"phase": "first", "window": [now - 1, now],
                  "issued": {"owner": "a" * 64, "reader": "b" * 64}}
        history = SimpleNamespace(repo=repo, head="c" * 40, size=102, entries=[1] * 4, commits=[{"ctime": now}])
        initial = {"Branch": [[1, repo, "master", START]], "RepoInfo": [[1, repo, "personal", now - 1]],
                   "SharedRepo": [[1, repo, probe.OWNER, probe.READER, "r"]], "RepoSize": [], "RepoFileCount": [],
                   "RepoUserToken": [], "RepoTokenPeerInfo": [], "LastGCID": []}
        keys = dict.fromkeys(initial, 1)
        observed = {
            "Branch": [[1, repo, "master", history.head]], "RepoInfo": [[1, repo, "personal", now]],
            "SharedRepo": [], "RepoSize": [[1, repo, 102, history.head]], "RepoFileCount": [[1, repo, 4]],
            "LastGCID": [],
            "RepoUserToken": [[1, repo, probe.OWNER, "a" * 64], [2, repo, probe.READER, "b" * 64]],
            "RepoTokenPeerInfo": [[1, "a" * 64, probe.device("owner"), "127.0.0.1", "owner", now, None],
                                  [2, "b" * 64, probe.device("reader"), "127.0.0.1", "reader", now, None]],
        }
        counters = keys.copy()
        self.assertEqual(fixture.check_database(deepcopy(initial), counters, history, result, observed), observed)
        self.assertEqual(counters["LastGCID"], 6)
        for table, index, field, value in (("RepoTokenPeerInfo", 1, 2, probe.device("owner")),
                                           ("RepoTokenPeerInfo", 0, 5, now + 1),
                                           ("RepoUserToken", 1, 2, probe.OWNER),
                                           ("RepoSize", 0, 3, START), ("RepoFileCount", 0, 2, 5)):
            bad = deepcopy(observed)
            bad[table][index][field] = value
            with self.assertRaises(ValueError):
                fixture.check_database(deepcopy(initial), keys.copy(), history, result, bad)

    def test_notification_database_must_belong_to_this_copy(self):
        for backend in ("sqlite", "mysql"):
            processes = []
            for i in range(2):
                suffix = str(i) if backend == "sqlite" else "core"
                processes.append({"container": f"server-{i}", "notification_db": {
                    "dedicated": backend == "sqlite", "connections": 1,
                    "uuid": suffix, "container": "db-" + suffix,
                }})
            report = {"mysql_uuid": "core" if backend == "mysql" else None, "processes": processes}
            fixture.check_dependencies(backend, [report])
            with self.assertRaises(ValueError):
                fixture.check_dependencies(backend, [report, report])
            for key, value in (("uuid", "1" if backend == "sqlite" else "other"),
                               ("container", "server-1"), ("connections", 0), ("dedicated", backend == "mysql")):
                bad = deepcopy(report)
                bad["processes"][0]["notification_db"][key] = value
                with self.assertRaises(ValueError):
                    fixture.check_dependencies(backend, [bad])

    def test_real_notification_identity_and_payload_preserved(self):
        import json
        import socket

        with patch.dict(sys.modules, {"live_notifications_probe": fixture.live.probe}):
            forward = runpy.run_path(str(Path(__file__).with_name("two_client_relay.py")))["forward_frame"]

        def frame(repo):
            content = {"repo_id": repo, "commit_id": "a" * 40}
            body = json.dumps({"type": "repo-update", "content": content}).encode()
            return b"\x81\x7e" + len(body).to_bytes(2, "big") + body

        a, b = socket.socketpair()
        c, d = socket.socketpair()
        with a, b, c, d:
            d.settimeout(1)
            link = {"subscriptions": 0, "updates": []}
            good = frame(probe.REPO)
            a.sendall(good)
            forward(b, c, False, None, link)
            self.assertEqual(d.recv(1024), good)
            self.assertEqual(link["updates"], ["a" * 40])
            a.sendall(frame("0" * 36))
            with self.assertRaises(ValueError):
                forward(b, c, False, None, link)
            self.assertEqual(link["updates"], ["a" * 40])

    def test_reject_unexpected_fields_before_recording(self):
        for field in ("result", "desktop", "link", "event"):
            payload, row = response("first")
            data = events()["first"]
            if field == "event":
                data["events"][0]["private"] = "hidden"
                with self.assertRaises(ValueError) as failure:
                    fixture.check_events(data, START, None, None)
            else:
                owner = row["desktops"]["owner"]
                {"result": row, "desktop": owner, "link": owner["links"][0]}[field]["private"] = "hidden"
                with self.assertRaises(ValueError) as failure:
                    fixture.verify(payload, row, ARTIFACTS)
            self.assertNotIn("hidden", str(failure.exception))
