"""普通库首次文件写入的对象、即时发布、原版客户端和副本隔离断言。"""

from contextlib import contextmanager
from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

if __package__:
    from . import first_file_fixture as fixture, read_rpc_matrix as rpc
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe):
            from . import first_file_probe as probe
else:
    import first_file_fixture as fixture
    import first_file_probe as probe
    import read_rpc_matrix as rpc

v1 = fixture.v1
RID = "00000000-0000-4000-8000-000000000001"
API = SimpleNamespace(REVISION=fixture.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)))


def history(length=5):
    h = v1.History(RID)
    for t in range(1700000000, 1700000000 + length):
        h.append([t, t], t, t, t)
    return h


def storage(root):
    h = history()
    path = root / "seafile-data/storage"
    for key, data in h.objects.items():
        file = path / key
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(zlib.compress(data) if key.startswith("fs/") else data)
    template = path / "commits/template/ab/cd"
    template.parent.mkdir(parents=True)
    template.write_bytes(b"system")
    return h, path, template


class ObjectsTest(unittest.TestCase):
    def test_v1_bytes_names_and_parent_chain(self):
        h = history()
        self.assertEqual(len(h.objects), 18)
        self.assertEqual(h.head, "6939d2aa99faaf06da4d8351aa490961c1283ef7")
        self.assertEqual(h.commits[-1]["parent_id"], "89778735b56b97d727b8c1c575ced900090ba548")
        self.assertEqual(h.commits[-2]["description"], 'Added "首次 写入.txt"')
        self.assertEqual(h.commits[-2]["root_id"], "30b261403ae64996f1834afd451ac789e25f6b74")
        self.assertEqual([e["name"] for e in h.entries], ["首次 写入.txt", "z-已有.txt", "a-C.txt"])
        self.assertEqual(h.entries[0]["id"], "7f8f8b191b36484f6bb7f3a959163694b8dfaeff")
        self.assertEqual(h.size, 300)
        with self.assertRaises(ValueError):
            v1.History("not-a-repo")
        h = history(3)
        h.append([10, 12], 12, 11, 10)
        for times in ((11, 11, 12), (13, 12, 10), (11.0, 11, 10), (11, 11, 9)):
            with self.assertRaisesRegex(ValueError, "窗口"):
                history(3).append([10, 12], *times)

    def test_parent_is_checked_outside_commit_id(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            h, path, _ = storage(root)
            template = h.verify(root)
            file = path / "commits" / RID / h.head[:2] / h.head[2:]
            commit = json.loads(file.read_bytes())
            commit["parent_id"] = h.commits[-3]["commit_id"]
            file.write_bytes(json.dumps(commit, ensure_ascii=False).encode())
            self.assertEqual(v1.commit_id(file.read_bytes()), h.head)
            with self.assertRaisesRegex(ValueError, "父链"):
                h.verify(root, template)

    def test_raw_fs_block_and_historical_objects_are_all_checked(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            h, path, template_file = storage(root)
            template = h.verify(root)
            for kind, corrupt, reason in (
                ("fs", lambda data: zlib.compress(zlib.decompress(data) + b" "), "ID"),
                ("fs", lambda data: data + b"tail", "尾部"),
                ("blocks", lambda data: data[:-1] + b"!", "ID"),
                ("commits", lambda data: data.replace(b"Created library", b"wrong"), "ID"),
            ):
                file = path / next(k for k in h.objects if k.startswith(kind + "/"))
                data = file.read_bytes()
                file.write_bytes(corrupt(data))
                with self.subTest(kind=kind), self.assertRaisesRegex(ValueError, reason):
                    h.verify(root, template)
                file.write_bytes(data)
            template_file.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "模板"):
                h.verify(root, template)
            file.unlink()
            with self.assertRaisesRegex(ValueError, "缺少"):
                h.verify(root, template)


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.previous = {
            "Branch": [[1, "template", "master", "other"], [2, RID, "master", history(3).head]],
            "RepoInfo": [[2, RID, v1.NAME, 1700000002, 1, 0, v1.OWNER, 0, None]],
            "RepoSize": [[1, RID, 14, history(3).head]],
            "RepoFileCount": [[1, RID, 1]],
        }
        self.h = history(4)
        self.current = fixture.published(self.previous, self.h)
        self.pending = {**self.current, "RepoSize": self.previous["RepoSize"],
                        "RepoFileCount": self.previous["RepoFileCount"]}

    def test_immediate_commit_and_atomic_stats(self):
        self.assertTrue(fixture.check_rows(self.current, self.h, self.previous))
        self.assertFalse(fixture.check_rows(self.pending, self.h, self.previous))
        for table, row, index, value in (
            ("Branch", 1, 3, history(3).head), ("Branch", 0, 3, self.h.head),
            ("RepoInfo", 0, 3, 1700000002), ("RepoInfo", 0, 0, 3),
            ("RepoSize", 0, 3, history(3).head), ("RepoFileCount", 0, 2, 1),
        ):
            rows = deepcopy(self.current)
            rows[table][row][index] = value
            with self.subTest(table=table), self.assertRaises(ValueError):
                fixture.check_rows(rows, self.h, self.previous)

    def test_statistics_timeout_does_not_pass(self):
        session = SimpleNamespace(history=self.h, rows=self.previous, stats={},
                                  probe=Mock(return_value=([], self.current)))
        with patch.object(fixture.time, "monotonic", side_effect=[0, 31]), self.assertRaises(TimeoutError):
            fixture.Session.settle(session, "late", self.pending)
        with patch.object(fixture.time, "sleep"):
            fixture.Session.settle(session, "published", self.pending)
        self.assertEqual(session.rows, self.current)
        self.assertFalse(session.stats["published"]["immediate"])
        self.assertTrue(session.stats["published"]["converged"])

    def test_mysql_dump_only_normalizes_implicit_column_charset(self):
        db = Mock()
        db.query.return_value = ""
        column = b"  \x60path\x60 text COLLATE utf8mb4_general_ci,"
        db.snapshot.return_value = column
        initial = fixture.stopped(API, None, db)
        db.snapshot.return_value = column.replace(b" COLLATE", b" CHARACTER SET utf8mb4 COLLATE")
        self.assertEqual(fixture.stopped(API, None, db), initial)
        for changed in (column.replace(b"general", b"other"), column + b"\nINSERT INTO other VALUES (1);"):
            db.snapshot.return_value = changed
            self.assertNotEqual(fixture.stopped(API, None, db), initial)

    def test_install_rejects_modified_sql(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "config.sql").write_text("SELECT 1;")
            with self.assertRaisesRegex(ValueError, "安装 SQL"):
                fixture.install(API, root, None, root)


class ReplayTest(unittest.TestCase):
    def test_single_client_call_and_actual_peer(self):
        request = [fixture.POST, RID, v1.INPUT, "/docs", "x", None]
        client = SimpleNamespace(peer=42, calls=0)
        raw = {"ret": -1, "err_code": 503, "err_msg": "Argument should not be null"}

        def call(actual, req):
            self.assertEqual(req, request)
            actual.calls += 1
            return fixture.compact(raw), raw, {"error": raw["err_msg"]}

        with patch.object(probe, "client_for", return_value=client), patch.object(probe.cc, "call", side_effect=call):
            result = probe.run({"pid": 42, "requests": [request]})
            self.assertEqual(client.calls, 1)
            self.assertEqual(result["calls"][0]["text"], fixture.compact(raw))
            self.assertEqual(result["calls"][0]["typed"], {"error": raw["err_msg"]})
            for pid, calls in ((43, 0), (42, 1)):
                client.calls = calls
                with self.assertRaisesRegex(ValueError, "调用次数"):
                    probe.run({"pid": pid, "requests": [request]})

    def test_compare_original_byte_order_while_checking_each_replaced_field(self):
        def record(stamp, *, decoded=None, reverse=False):
            fields = {"id": "a" * 40, "ctime": stamp, "parent-id": "b" * 40}
            raw = {"ret": dict(reversed(fields.items())) if reverse else fields}
            typed = rpc.expected_decoded(fixture.COMMIT, raw)
            if decoded is not None:
                typed["ret"]["ctime"] = decoded
            call = {"request": [fixture.COMMIT, RID, 1, fields["id"]],
                    "typed": typed, "text": fixture.compact(raw)}
            cases = []
            fixture.record(API, cases, "commit", call, fields, ("id", "ctime", "parent-id"))
            return cases[0]

        self.assertEqual(record(11), record(12))
        self.assertNotEqual(record(11)["raw"], record(11, reverse=True)["raw"])
        with self.assertRaisesRegex(ValueError, "解码"):
            record(11, decoded="11")

    def test_compare_two_originals_before_separate_candidate(self):
        seed = SimpleNamespace(info={"process": {"container": "seed"}})
        candidate = Mock()
        factories = []

        def copy(api, backend, original, factory, programs):
            factories.append(factory)
            return {"cases": [{"name": "ok"}], "input_sha256": "snapshot",
                    "processes": [{"container": str(len(factories))}]}

        with patch.object(fixture, "prepare", return_value=seed), patch.object(fixture, "run_copy", side_effect=copy):
            result = fixture.run(API, "sqlite", candidate)
            self.assertTrue(result["candidate_checked"])
            self.assertEqual(factories, [None, None, candidate])
            factories.clear()
            with patch.object(fixture.share.cc, "compare", side_effect=ValueError("副本不符")):
                with self.assertRaisesRegex(ValueError, "副本不符"):
                    fixture.run(API, "sqlite", candidate)
            self.assertEqual(factories, [None, None])

    def test_handoff_always_stops_and_uses_the_last_export(self):
        events = []
        exports = iter(["written", "restarted", "continued", "verified"])

        @contextmanager
        def server(role, root, db):
            events.append((role, (root / "state").read_text()))
            yield SimpleNamespace(stop_and_export=lambda dest: (dest / "state").write_text(next(exports)))
            events.append("stopped")

        api = SimpleNamespace(CServer=lambda root, db: server("c", root, db),
                              storage_manifest=lambda root: {}, digest=API.digest)
        with TemporaryDirectory() as tmp, patch.object(fixture.share, "identify", return_value={}), \
                patch.object(fixture.share, "database", return_value="snapshot"), \
                patch.object(fixture, "stopped", return_value=({}, "other")), \
                patch.object(v1.History, "verify"), patch.object(fixture, "Session") as session:
            root = Path(tmp)
            (root / "state").write_text("seed")
            seed = SimpleNamespace(root=root, history=history(3), rows={}, template={}, snapshot=None,
                                   info={"other_sha256": "other", "storage": {}})
            session.return_value.rows = {}
            session.return_value.frames = []
            fixture.run_copy(api, "sqlite", seed, lambda root, db: server("candidate", root, db), {})
            self.assertEqual(events, [("candidate", "seed"), "stopped", ("candidate", "written"), "stopped",
                                      ("c", "restarted"), "stopped", ("c", "continued"), "stopped"])
            self.assertEqual([c.args for c in session.return_value.write.call_args_list], [("first",), ("takeover",)])
            self.assertEqual((root / "state").read_text(), "seed")

    def test_reject_shared_instances_and_different_input(self):
        sample = {"cases": [{"name": "ok"}], "input_sha256": "snapshot", "mysql_uuid": "instance1",
                  "processes": [{"container": "one"}]}
        second = {**sample, "processes": [{"container": "two"}], "mysql_uuid": "instance2"}
        for change in ({"mysql_uuid": "instance1"}, {"input_sha256": "other"},
                       {"processes": [{"container": "one"}]}, {"cases": [{"name": "missing"}]}):
            with self.assertRaises(ValueError):
                fixture.share.cc.compare(API, [sample, {**second, **change}], {"backend": "mysql", "container": "seed"})


if __name__ == "__main__":
    unittest.main()
