"""核实 SeafDAV 实例边界、两次发布、后端统计、重启和原版接管。"""

from contextlib import nullcontext, redirect_stdout
from copy import deepcopy
from io import StringIO
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

if __package__:
    from . import read_rpc_matrix as rpc, seafdav_fixture as fixture
else:
    import read_rpc_matrix as rpc
    import seafdav_fixture as fixture

API = SimpleNamespace(digest=lambda value: rpc.sha(rpc.canonical(value)))
REPO, probe, v1 = fixture.REPO, fixture.probe, fixture.v1


def response(phase, before):
    return {"pid": 7, "peer_pid": 7, "backend": "sqlite", "phase": phase, "dav_pid": 8, "worker_pid": 9,
            "port": 8080, "core_port": 8082, "python": "3.10.12", "client": fixture.share.CLIENT,
            "client_sha256": fixture.web.CLIENT_SHA, "before": before,
            "after": before if phase == "verify" else "d" * 40, "window": [100, 104],
            "cases": probe.expected_cases(phase)}


class SeafDAVFixtureTests(unittest.TestCase):
    def test_reject_wrong_peer_listener_phase_and_incomplete_or_extra_cases(self):
        for phase in probe.PHASES:
            payload = {"pid": 7, "backend": "sqlite", "phase": phase}
            before = "a" * 40
            actual = response(phase, before)
            fixture.verify(payload, actual, before)
            wrong = {"pid": 8, "peer_pid": 6, "dav_pid": 7, "worker_pid": 8, "port": 8082, "core_port": 8080,
                     "python": "3.12.12", "client": "other", "client_sha256": "", "backend": "mysql",
                     "before": "b" * 40, "after": "c" * 40 if phase == "verify" else before,
                     "window": [104, 100], "phase": "unknown", "cases": actual["cases"][:-1], "extra": "private"}
            for key, value in wrong.items():
                with self.subTest(phase=phase, key=key), self.assertRaises(ValueError):
                    fixture.verify(payload, {**actual, key: value}, before)
            actual["cases"][0]["extra"] = "private"
            with self.assertRaises(ValueError) as error:
                fixture.verify(payload, actual, before)
            self.assertNotIn("private", str(error.exception))

    def test_only_candidate_writes_before_handoff_and_each_stop_exports(self):
        api, candidate, server = Mock(__file__="replay.py"), Mock(), Mock()
        api.CServer.return_value = candidate.return_value = nullcontext(server)
        server.evidence = {"binary": "test", "socket": "pipe", "config": fixture.web.config("sqlite", "internal")}
        before = "a" * 40
        rows = {"Branch": [[1, REPO, "master", before]]}
        for phase in probe.PHASES:
            server.run.return_value = response(phase, before)
            with patch.object(fixture.web, "identify", return_value={"pid": 7}) as identify, \
                    patch.object(fixture.objects, "poll", return_value=rows), patch.object(fixture, "wait_stats"):
                _, process, _ = fixture.run_phase(api, "sqlite", "img", None, "in", phase, rows, phase,
                                                   candidate, {"image": "img"})
            self.assertEqual(identify.call_args.args[4], phase in ("handoff", "verify"))
            self.assertEqual((process["dav_port"], process["core_port"]), (8080, 8082))
            server.stop_and_export.assert_called_with(phase)
        self.assertEqual((candidate.call_count, api.CServer.call_count), (2, 2))

    def test_reusing_seed_database_stops_before_startup(self):
        api = Mock()
        api.MySQLSandbox.return_value = nullcontext(Mock())
        with TemporaryDirectory() as tmp, patch.object(fixture.base, "restore", return_value="same"), \
                self.assertRaisesRegex(ValueError, "造数实例"):
            fixture.run_copy(api, "mysql", "img", Path(tmp), b"dump", {"mysql_uuid": "same"}, None, {})
        api.CServer.assert_not_called()

    def test_c_self_compare_precedes_candidate_and_timeout_does_not_print_partial_results(self):
        api = SimpleNamespace(REVISION=fixture.share.REVISION, canonical=json.dumps)
        out = StringIO()
        with patch.object(fixture.dav, "checked_image", return_value="img"), \
                patch.object(fixture.hub, "baseline", return_value=nullcontext((api, Path("sql")))), \
                patch.object(fixture.data, "prepare", return_value=(None, {})), \
                patch.object(fixture.data, "storage", return_value={}), patch.object(fixture, "run_copy") as run, \
                patch.object(fixture.cc, "compare", side_effect=ValueError("对照失败")), redirect_stdout(out):
            args = ["--server-repo", ".", "--candidate", "candidate"]
            with self.assertRaisesRegex(ValueError, "sqlite C2 副本对照"):
                fixture.main(args)
            self.assertEqual(run.call_count, 2)
            self.assertTrue(all(call.args[-2] is None for call in run.call_args_list))

            def timeout(*args):
                with fixture.step("restart"):
                    raise subprocess.TimeoutExpired(["private"], 120)

            run.side_effect = timeout
            with self.assertRaisesRegex(ValueError, "sqlite C1 restart 超时") as error:
                fixture.main(args)
            self.assertNotIn("private", str(error.exception))
        self.assertEqual(out.getvalue(), "")


class StoppedCopyTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        _, source = fixture.data.prepare(API, "sqlite", self.root, "granted", None, record_uuid=True)
        self.assertIsNone(source["mysql_uuid"])
        self.rows, _, _ = fixture.sql.stopped(API, self.root, None)
        self.history, self.other = fixture.seed_history(self.root, self.rows)
        self.initial = self.history.head

    def store(self, kind, raw):
        oid = v1.commit_id(raw) if kind == "commits" else v1.sha1(raw)
        path = self.root / "seafile-data/storage" / kind / REPO / oid[:2] / oid[2:]
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(zlib.compress(raw) if kind == "fs" else raw)
        return oid

    def publish(self, parent, body, mtime, ctime):
        oid = v1.ZERO
        if body:
            self.store("blocks", body)
            oid = self.store("fs", v1.fs_bytes(v1.file_object(body)))
        entry = {"name": probe.NAME, "id": oid, "mtime": mtime, "size": len(body),
                 "mode": 0o100644, "modifier": fixture.share.OWNER}
        root = self.store("fs", v1.fs_bytes({"dirents": [entry], "type": 3, "version": 1}))
        action = "Modified" if body else "Added"
        commit = dict(self.history.commits[0], parent_id=parent, root_id=root, ctime=ctime,
                      description=f'{action} "{probe.NAME}"')
        commit["commit_id"] = v1.commit_id(json.dumps(commit).encode())
        return self.store("commits", json.dumps(commit, ensure_ascii=False).encode())

    def check(self, phase, head, window):
        return fixture.check_storage(self.root, self.history, self.other, {
            "phase": phase, "before": self.history.head, "after": head, "window": window,
        })

    def test_create_replaces_empty_commit_and_reuses_statistics_after_overwrite(self):
        empty = self.publish(self.initial, b"", 100, 101)
        first = self.publish(empty, probe.content("first"), 102, 104)
        summary = self.check("first", first, [100, 104])
        self.assertEqual(summary["empty"], {"head": empty, "parent": self.initial,
                         "root": self.history.commits[1]["root_id"], "mtime": 100, "ctime": 101})
        self.assertEqual((summary["parent"], summary["mtime"], summary["ctime"]), (empty, 102, 104))
        counters = {"RepoSize": 80, "RepoFileCount": 99}
        rows = fixture.check_database(self.rows, counters, self.history, "first")
        self.assertEqual(fixture.target(rows, "RepoSize", REPO), [80, REPO, len(probe.content("first")), first])
        for phase, stamp in (("restart", 105), ("handoff", 107)):
            head = self.publish(self.history.head, probe.content(phase), stamp, stamp + 1)
            summary = self.check(phase, head, [stamp, stamp + 1])
            self.assertNotIn("empty", summary)
            rows = fixture.check_database(rows, counters, self.history, phase)
            self.assertEqual(fixture.target(rows, "RepoFileCount", REPO), [99, REPO, 1])
            self.assertEqual(fixture.target(rows, "RepoSize", REPO), [80, REPO, len(probe.content(phase)), head])
            self.assertEqual(fixture.target(rows, "RepoInfo", REPO)[3], stamp + 1)
            self.assertEqual(counters, {"RepoSize": 81, "RepoFileCount": 100})
        self.assertEqual(self.check("verify", head, [111, 112])["ctime"], 108)
        self.assertEqual(fixture.check_database(rows, counters, self.history, "verify"), rows)
        self.store("blocks", b"extra")
        with self.assertRaisesRegex(ValueError, "未预期"):
            self.check("verify", head, [111, 112])

    def test_missing_initial_empty_commit_and_out_of_window_times_fail(self):
        head = self.publish(self.initial, probe.content("first"), 100, 101)
        with self.assertRaisesRegex(ValueError, "空文件提交"):
            self.check("first", head, [100, 101])
        empty = self.publish(self.initial, b"", 100, 101)
        head = self.publish(empty, probe.content("first"), 102, 104)
        with self.assertRaisesRegex(ValueError, "窗口"):
            self.check("first", head, [101, 104])
        with self.assertRaisesRegex(ValueError, "窗口"):
            self.check("first", head, [100, 103])

    def test_rejects_modified_parent_even_when_commit_hash_is_unchanged(self):
        empty = self.publish("f" * 40, b"", 100, 101)
        head = self.publish(empty, probe.content("first"), 102, 104)
        with self.assertRaisesRegex(ValueError, "父链"):
            self.check("first", head, [100, 104])

    def test_readonly_grant_and_statistics_must_match(self):
        wrong = deepcopy(self.rows)
        fixture.target(wrong, "SharedRepo", REPO)[-1] = "rw"
        with self.assertRaisesRegex(ValueError, "只读"):
            fixture.seed_history(self.root, wrong)
        with patch.object(fixture.objects, "poll", return_value=self.rows), \
                patch.object(fixture.time, "monotonic", side_effect=[0, 31]), \
                self.assertRaisesRegex(ValueError, "未收敛"):
            fixture.wait_stats(None, None, {"phase": "first", "after": self.initial})


if __name__ == "__main__":
    unittest.main()
