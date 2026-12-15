"""v10 夹具的独立失败路径检查。"""

from contextlib import nullcontext, redirect_stderr
from copy import deepcopy
import io
import json
from pathlib import Path
import runpy
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import v10_admin_fixture as fixture
else:
    import v10_admin_fixture as fixture

two, inputs, checks = fixture.two, fixture.inputs, fixture.checks
ARTIFACTS = dict(desktop_sha256="a" * 64, notification_sha256="b" * 64)


def first():
    devices, clone, single, imported = {}, {}, {}, {}
    heads = dict(seed="1" * 40, single="2" * 40, batch="3" * 40)
    for i, device in enumerate(inputs.DEVICES):
        common = dict(dirs=["shared", "shared/nested"])
        clone[device] = dict(common, head=heads["seed"], files=two.probe.manifest(inputs.SEED))
        single[device] = dict(common, head=heads["single"], files=two.probe.manifest(inputs.SINGLE))
        imported[device] = dict(common, head=heads["batch"], files=two.probe.manifest(inputs.FILES))
        devices[device] = dict(pid=i + 10, device=two.probe.device(device), root=str(two.probe.ROOT / device),
                               port=18081 + i, sha256=ARTIFACTS["desktop_sha256"],
                               links=[dict(subscriptions=1, heartbeat=True, updates=[heads["single"], heads["batch"]])],
                               requests=[[32100 + j, "GET", route, 200]
                                         for j, route in enumerate(["download", "jwt-token", "download", "download"] +
                                                                   ["block"] * 4)])
    batch = [{"name": name, "id": two.live.probe.file_id(data), "size": len(data)}
             for name, data in inputs.IMPORTS.items() if name.startswith("batch-")]
    receipt = dict(single='{"ret":0}', batch=json.dumps({"ret": json.dumps(batch)}, separators=(",", ":")))
    sync = dict(desktops=devices, clone=clone, single=single, imported=imported, receipt=receipt,
                notification_pid=4, notification_sha256=ARTIFACTS["notification_sha256"])
    return dict(process=dict(pid=1), heads=heads, sync=sync, hub=dict(hub_pid=2, redis_pid=3))


def sample(index):
    row = dict(input_sha256="seed", fsck=dict(container=f"fsck-{index}"))
    for name in ("first", "restart", "takeover"):
        row[name] = dict(process=dict(container=f"{name}-{index}"), stable_sha256=name)
    row["first"].update(admin=dict(nonstaff=403), search=dict(cold_cache_user_search=500),
                        files=two.probe.manifest(inputs.FILES),
                        notification_db=dict(container=f"mysql-{index}", uuid=index))
    return row


class V10Admin(unittest.TestCase):
    def test_probe_rejects_unowned_listener(self):
        identity = SimpleNamespace(listeners=Mock(return_value=False))
        with patch.dict(sys.modules, c_identity=identity), patch.object(sys, "path", [str(fixture.HERE), *sys.path]):
            probe = runpy.run_path(str(fixture.PROBE))
            with self.assertRaisesRegex(ValueError, "核心监听"):
                probe["core_listeners"](17)
        identity.listeners.assert_called_once_with(Path("/proc/17"), "/tmp/seaf/seafile-data/seafile.sock", 8082)

    def test_listener_evidence_matches_launched_core_at_both_boundaries(self):
        process = dict(pid=17, binary="/tmp/seaf/seaf-server", sha256="a" * 64,
                       socket="/tmp/seaf/seafile-data/seafile.sock", container="core")
        endpoint = dict(host="127.0.0.1", port=8082, **{k: v for k, v in process.items() if k != "container"})
        good = dict(before=endpoint.copy(), after=endpoint.copy())
        checks.listeners(process, good)
        with self.assertRaisesRegex(ValueError, "核心监听"):
            checks.listeners(process, None)
        for key in good:
            with self.assertRaisesRegex(ValueError, "核心监听"):
                checks.listeners(process, {key: endpoint})
            for change in (dict(pid=18), dict(binary="/opt/c/bin/seaf-server"), dict(sha256="b" * 64),
                           dict(socket="/tmp/other.sock"), dict(host="0.0.0.0"), dict(port=18082)):
                wrong = deepcopy(good)
                wrong[key].update(change)
                with self.subTest(key=key, change=change), self.assertRaisesRegex(ValueError, "核心监听"):
                    checks.listeners(process, wrong)
        other = dict(endpoint, pid=18)
        with self.assertRaisesRegex(ValueError, "核心监听"):
            checks.listeners(process, dict(before=other, after=other))

    def test_requires_both_devices_and_all_imports(self):
        original = first()
        checks.sync(original, ARTIFACTS, two)
        for change in (
            lambda r: r["desktops"].pop("right"),
            lambda r: r["desktops"]["left"].update(pid=11),
            lambda r: r["desktops"]["right"].update(port=18081),
            lambda r: r["desktops"]["left"]["requests"].pop(),
            lambda r: r["desktops"]["right"]["links"][0].pop("heartbeat"),
            lambda r: r["desktops"]["right"]["links"][0]["updates"].reverse(),
            lambda r: r["clone"]["left"].update(head="3" * 40),
            lambda r: r["single"]["right"]["files"].pop("single.txt"),
            lambda r: r["imported"]["left"]["files"].pop("single.txt"),
            lambda r: r["imported"]["right"]["files"].pop("batch-two.txt"),
            lambda r: r["receipt"].update(single='{"ret":1}'),
            lambda r: r["receipt"].update(batch='{"ret":"[]"}'),
        ):
            item = deepcopy(original)
            change(item["sync"])
            with self.assertRaises(ValueError):
                checks.sync(item, ARTIFACTS, two)

    def test_rejects_wrong_database_and_skipped_cases(self):
        fixture.compare([sample(i) for i in range(3)])
        for change in (
            lambda r: r.update(input_sha256="other"),
            lambda r: r["first"]["notification_db"].update(uuid=0),
            lambda r: r["restart"]["process"].update(container="first-1"),
            lambda r: r["takeover"].update(stable_sha256="different"),
            lambda r: r["first"]["admin"].update(nonstaff=200),
            lambda r: r["first"]["files"].pop("seed.md"),
            lambda r: r["first"]["search"].update(cold_cache_user_search=200),
        ):
            wrong = sample(2)
            change(wrong)
            with self.assertRaises(ValueError):
                fixture.compare([sample(0), sample(1), wrong])

    def test_failed_control_stops_before_candidate(self):
        args = SimpleNamespace(server_repo="server", candidate="release", backend="sqlite")
        api = Mock()
        with patch.object(fixture.build, "checked_image", return_value="image"), \
                patch.object(fixture.build, "artifacts", return_value=ARTIFACTS), \
                patch.object(fixture.hub, "baseline", return_value=nullcontext((api, None))), \
                patch.object(fixture, "install"), patch.object(fixture, "prepare", return_value=(None, None, {})), \
                patch.object(fixture, "run_copy", side_effect=[sample(0), sample(0)]) as run, \
                redirect_stderr(io.StringIO()), self.assertRaisesRegex(ValueError, "sqlite C2"):
            fixture.run(args, {})
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(call.args[6] is None for call in run.call_args_list))

    def test_reject_parent_not_in_commit_hash(self):
        parent = dict(commit_id="1" * 40, ctime=1, repo_name="v10-work", repo_desc=inputs.DESC,
                      root_id=checks.v1.ZERO, description="Created library")
        history = checks.v1.History("2526f1ca-635b-4eb4-baf3-0db7fc20ff77")
        history.commits.append(parent)
        rename = dict(parent, parent_id=parent["commit_id"], ctime=2, repo_name="v10-renamed",
                      repo_desc="", description="Changed library name or description")
        oid = checks.v1.commit_id(json.dumps(rename).encode())
        rename.update(parent_id="9" * 40, commit_id=oid)
        self.assertEqual(checks.v1.commit_id(json.dumps(rename).encode()), oid)
        heads = {key: oid for key in ("rename", "nested", "seed", "single", "batch")}
        result = dict(phase="first", heads=dict(heads, before=parent["commit_id"]), window=[1, 10])
        with patch.object(checks.objects, "commit", return_value=rename), self.assertRaisesRegex(ValueError, "父链"):
            checks.published(None, history, result)
