"""普通建库的冻结协议、对象持久化、统计与交接顺序。"""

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
    from . import read_rpc_matrix as rpc, repo_create_fixture as fixture
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe):
            from . import first_file_probe
            with patch.dict(sys.modules, first_file_probe=first_file_probe):
                from . import repo_create_probe as probe
else:
    import read_rpc_matrix as rpc
    import repo_create_fixture as fixture
    import repo_create_probe as probe

API = SimpleNamespace(REVISION=fixture.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)), file_sha256=probe.digest)
RID = "00000000-0000-4000-8000-000000000001"
START = 1700000000


def history(written=False):
    h = fixture.History(RID)
    h.append([START, START], START)
    if written:
        h.append([START + 1, START + 3], START + 2, START + 1)
    return h


def seed_rows():
    return {name: [[1, fixture.TEMPLATE]] for name in fixture.first.TABLES}


def report(index):
    return {"repo": f"repo-{index}", "mysql_uuid": f"db-{index}", "input_sha256": "same",
            "processes": [{"container": f"{index}-{phase}"} for phase in fixture.PHASES],
            "phases": dict.fromkeys(fixture.PHASES),
            "cases": [{"phase": phase, "name": step[0], "method": step[1][0]}
                      for phase, steps in fixture.plan().items() for step in steps]}


class ProtocolTest(unittest.TestCase):
    def test_frozen_steps_and_template_checks(self):
        plan = fixture.plan()
        self.assertEqual(list(plan), list(fixture.PHASES))
        self.assertEqual([len(steps) for steps in plan.values()], [4, 2, 5, 6])
        self.assertEqual(plan["steps"][0][1], ["seafile_create_repo", "v6 ordinary", "compatibility fixture",
                                              "owner@example.test", None, 2, None, None])
        self.assertEqual(plan["steps"][2][1], ["pop_event", "seaf_server.event"])
        self.assertEqual(plan["after_restart"][0][2:], ({"ret": None}, {"ret": []}))
        for steps in plan.values():
            self.assertEqual(steps[-1][1], ["get_system_default_repo_id"])
        with self.assertRaisesRegex(ValueError, "摘要"):
            with patch.object(fixture, "REQUESTS", "wrong"):
                fixture.plan()

    def test_reject_same_missing_event_and_duplicates_across_both_copies(self):
        copies = [report(1), report(2)]
        fixture.compare(API, "mysql", copies)
        for change in ("repo", "mysql_uuid", "input_sha256", "processes"):
            pair = deepcopy(copies)
            pair[1][change] = "other" if change == "input_sha256" else pair[0][change]
            with self.subTest(change=change), self.assertRaises(ValueError):
                fixture.compare(API, "mysql", pair)
        for copy in copies:
            copy["cases"].pop(2)
        with self.assertRaisesRegex(ValueError, "步骤缺失"):
            fixture.compare(API, "mysql", copies)

    def test_frozen_bytes_request_and_decode_are_independently_checked(self):
        plan = fixture.plan()
        symbols = {"repo": RID, "head": history().head}
        for phase, index in (("steps", 0), ("steps", 2), ("after_restart", 0), ("after_c_handoff", 1)):
            step = plan[phase][index]
            call = {"request": API.digest(fixture.cc.substitute(step[1], symbols)),
                    "text": fixture.first.compact(fixture.cc.substitute(step[2], symbols)),
                    "typed": fixture.cc.substitute(step[3], symbols)}
            fixture.record(API, phase, [], step, call, symbols)
            for change in ({"request": "wrong"}, {"text": '{"ret":1}'}, {"text": " " + call["text"]},
                           {"typed": {"ret": False}}):
                with self.subTest(step=step[0], change=change), self.assertRaises(ValueError):
                    fixture.record(API, phase, [], step, {**call, **change}, symbols)

    def test_real_binary_or_client_mismatch_stops_before_rpc(self):
        payload = {"pid": 42, "binary": "/tmp/seaf/seaf-server", "sha256": "candidate",
                   "client_sha256": "client", "config": "config", "requests": [], "queries": {}}
        with patch.dict(probe.os.environ, SEAFILE_CENTRAL_CONF_DIR="/tmp/conf"), \
                patch.object(probe.rpc, "run") as run, patch.object(probe.os, "readlink") as binary, \
                patch.object(probe, "digest") as digest:
            binary.return_value = "/opt/c/bin/seaf-server"
            with self.assertRaisesRegex(ValueError, "实际服务"):
                probe.run(payload)
            binary.return_value = payload["binary"]
            digest.side_effect = ["original", "candidate", "other-client"]
            with self.assertRaisesRegex(ValueError, "实际服务"):
                probe.run(payload)
            with self.assertRaisesRegex(ValueError, "原版客户端"):
                probe.run(payload)
            run.assert_not_called()


class ObjectTest(unittest.TestCase):
    def test_exact_commit_ids_and_empty_file_tree(self):
        h = history(True)
        self.assertEqual(len(h.objects), 3)
        self.assertEqual(h.commits[0]["root_id"], fixture.v1.ZERO)
        self.assertIsNone(h.commits[0]["parent_id"])
        self.assertEqual(h.commits[1]["parent_id"], "d6a6d4d0169ace88388e5567a9f35198d6192e16")
        self.assertEqual(h.commits[1]["root_id"], "d7942b23a75c3ddff6313643d479fdd8eab3ddf4")
        self.assertEqual(h.head, "8ec2526d07b31ecb61a0833b75572c241a926ab0")
        self.assertEqual(h.entries[0]["id"], fixture.v1.ZERO)
        self.assertEqual(h.size, 0)
        for rid in (RID.replace("4000", "1000"), "bad", RID[:-1] + "A"):
            with self.assertRaises(ValueError):
                fixture.History(rid)
        for ctime, mtime in ((START, START), (START + 1, START), (START + 1, START + 2),
                             (START + 1.0, START + 1), (START + 3, START + 1)):
            with self.assertRaisesRegex(ValueError, "窗口"):
                history().append([START + 1, START + 2], ctime, mtime)

    def test_reject_wrong_parent_or_extra_block_even_with_correct_head(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "seafile-data/storage"
            h = history(True)
            objects = {**h.objects, "commits/template/ab/cd": b"original"}
            for key, data in objects.items():
                file = storage / key
                file.parent.mkdir(parents=True)
                file.write_bytes(zlib.compress(data) if key.startswith("fs/") else data)
            original = h.verify(root)
            block = storage / "blocks" / RID / "00" / ("0" * 38)
            block.parent.mkdir(parents=True)
            block.write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "未预期"):
                h.verify(root, original)
            block.unlink()
            commit = storage / "commits" / RID / h.head[:2] / h.head[2:]
            wrong = {**h.commits[1], "parent_id": None}
            commit.write_bytes(json.dumps(wrong).encode())
            self.assertEqual(fixture.v1.commit_id(commit.read_bytes()), h.head)
            with self.assertRaisesRegex(ValueError, "父链"):
                h.verify(root, original)


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.seed = seed_rows()
        self.empty = fixture.published(self.seed, history())
        self.pending = fixture.published(self.seed, history(True), pending=True)
        self.complete = fixture.published(self.seed, history(True))

    def test_empty_repo_has_five_new_rows_and_no_statistics(self):
        self.assertEqual({k for k in self.empty if self.empty[k] != self.seed[k]},
                         {"Repo", "RepoHead", "Branch", "RepoInfo", "RepoOwner"})
        self.assertEqual(self.empty["Branch"][-1], [2, RID, "master", history().head])
        self.assertEqual(self.complete["RepoSize"][-1], [2, RID, 0, history(True).head])
        self.assertEqual(self.complete["RepoFileCount"][-1], [2, RID, 1])
        with self.assertRaisesRegex(ValueError, "已有库"):
            fixture.published(self.empty, history())

    def test_creation_rejects_wrong_owner_branch_template_and_premature_stats(self):
        for table in ("RepoOwner", "RepoHead", "Branch", "SystemInfo", "RepoSize", "VirtualRepo"):
            rows = deepcopy(self.empty)
            rows[table][-1][-1] = "wrong"
            s = SimpleNamespace(symbols={"repo": RID}, probe=Mock(return_value=([START, START], rows)))
            with self.subTest(table=table), self.assertRaisesRegex(ValueError, "即时发布"):
                fixture.Session.create(s, self.seed, fixture.plan()["steps"][:3])

    def continue_write(self, *observations):
        s = SimpleNamespace(check=Mock(), symbols={"mtime": START + 1},
                            probe=Mock(side_effect=[([START + 1, START + 3], rows) for rows in observations]))
        return fixture.Session.continue_write(s, self.seed, history(), fixture.plan()["after_c_handoff"][:4])

    def test_atomic_statistics_cannot_regress_or_time_out(self):
        old, new = self.pending, self.complete
        self.assertTrue(self.continue_write(new, new, new)["immediate"])
        with patch.object(fixture.time, "sleep"):
            self.assertFalse(self.continue_write(old, old, old, new)["immediate"])
        partial = {**new, "RepoSize": old["RepoSize"]}
        for rows in ((partial, new, new), (new, old, new), (old, new, old)):
            with self.assertRaisesRegex(ValueError, "统计"):
                self.continue_write(*rows)
        with patch.object(fixture.time, "monotonic", side_effect=[0, 31]), self.assertRaises(TimeoutError):
            self.continue_write(old, old, old)

    def test_mysql_checks_counter_before_excluding_it_from_other_tables(self):
        db = Mock()
        rows = {"Repo": [[1, "old"]]}
        dump = b"CREATE TABLE `Repo` (\n) ENGINE=InnoDB AUTO_INCREMENT=2;\nINSERT INTO `Repo` VALUES (1);\n"
        with patch.object(fixture.first, "mysql_rows", return_value=rows):
            db.snapshot.return_value = dump
            before = fixture.stopped(API, None, db)[1]
            rows["Repo"].append([2, RID])
            with self.assertRaisesRegex(ValueError, "自增"):
                fixture.stopped(API, None, db)
            db.snapshot.return_value = dump.replace(b"=2;", b"=3;").replace(b"(1);", b"(1),(2);")
            self.assertEqual(fixture.stopped(API, None, db)[1], before)
            db.snapshot.return_value += b"INSERT INTO Other VALUES (1);"
            self.assertNotEqual(fixture.stopped(API, None, db)[1], before)


class ReplayTest(unittest.TestCase):
    def test_compare_two_originals_before_optional_candidate(self):
        candidate = Mock()
        factories = []

        def copy(api, backend, seed, factory, programs):
            factories.append(factory)
            return report(len(factories))

        with patch.object(fixture, "run_copy", side_effect=copy):
            result = fixture.run(API, "sqlite", candidate)
            self.assertTrue(result["candidate_checked"])
            self.assertEqual(factories, [None, None, candidate])
            factories.clear()
            with patch.object(fixture, "compare", side_effect=ValueError("自比失败")):
                with self.assertRaisesRegex(ValueError, "自比失败"):
                    fixture.run(API, "sqlite", candidate)
            self.assertEqual(factories, [None, None])

    def test_only_candidate_creates_and_restarts_then_c_takes_the_latest_export(self):
        events = []

        @contextmanager
        def server(role, root):
            original = (root / "state").read_text()
            events.append((role, original))
            yield SimpleNamespace(container_id="container", stop_and_export=lambda dest:
                                  (dest / "state").write_text(original + role))
            events.append("stopped")

        api = SimpleNamespace(CServer=lambda root, db: server("C", root), docker=lambda *args: "image",
                              digest=API.digest)
        rows = seed_rows()
        rows.update(SystemInfo=[[1, "default_repo_id", fixture.TEMPLATE]],
                    RepoOwner=[[1, fixture.TEMPLATE, "System"]])
        with TemporaryDirectory() as tmp, patch.object(fixture.share, "identify"), \
                patch.object(fixture.share, "database"), patch.object(fixture.share.data, "storage", return_value={}), \
                patch.object(fixture, "stopped", return_value=(rows, "other")), \
                patch.object(fixture, "published", return_value=rows), patch.object(fixture.History, "verify"), \
                patch.object(fixture, "Session") as session:
            root = Path(tmp)
            (root / "state").write_text("seed")
            seed = SimpleNamespace(root=root, objects={}, snapshot=None, plan=fixture.plan())
            session.return_value.create.return_value = history()
            session.return_value.frames = []
            fixture.share.database.return_value = "database"
            fixture.run_copy(api, "sqlite", seed, lambda root, db: server("R", root), {"image": "image"})
            self.assertEqual(events, [("R", "seed"), "stopped", ("R", "seedR"), "stopped",
                                      ("C", "seedRR"), "stopped", ("C", "seedRRC"), "stopped"])
            session.return_value.create.assert_called_once()
            session.return_value.continue_write.assert_called_once()
            self.assertEqual((root / "state").read_text(), "seed")


if __name__ == "__main__":
    unittest.main()
