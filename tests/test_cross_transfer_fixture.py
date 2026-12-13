"""跨库场景负对照。实际并发调度及两端 C 自比由真实镜像验证。"""

from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import cross_transfer_fixture as fx, read_rpc_matrix as rpc
else:
    import cross_transfer_fixture as fx
    import read_rpc_matrix as rpc

API = SimpleNamespace(REVISION=fx.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())
SOURCE, DEST = "2526f1ca-635b-4eb4-baf3-0db7fc20ff77", "d0e8d3ca-9855-4f51-a8dc-af711a6638d9"
TASK = "962f3c06-fa1f-440f-9241-02d8b9283a9f"
CASES = {w.name: w for w in fx.WRITES["steps"]}


class TaskTest(unittest.TestCase):
    def test_locked_input_and_configuration_boundaries(self):
        symbols, setup = fx.setup()
        self.assertEqual((symbols["source"], symbols["target"]), (SOURCE, DEST))
        self.assertEqual([item["frozen"] for item in setup], [True] * 6 + [False] * 6)
        self.assertEqual(fx.CONFIG, "[web_copy]\nmax_files=3\nmax_size=1\n")
        self.assertEqual(fx.QUOTA - fx.USAGE, 1 << 20)
        self.assertEqual(CASES["too-many"].sources, ("transfer", "guard.bin", "report.txt"))
        self.assertEqual(CASES["copy-directory-and-file"].progress, (3, 3))
        self.assertEqual(CASES["quota-equality"].status()["raw"]["ret"]["failed-reason"], "Quota is full")
        self.assertEqual(CASES["failed-publish"].status()["python"]["ret"]["failed_reason"], fx.INTERNAL)
        self.assertEqual(CASES["failed-publish"].progress, (1, 1))

    def test_modes_and_collision_names(self):
        sync = CASES["move-overwrite"]
        async_move = CASES["move-ignore-replace"]
        self.assertEqual(sync.item()["request"][-4:], [1, fx.obj.WRITER, 1, 1])
        self.assertEqual(async_move.item()["request"][-4:], [1, fx.obj.WRITER, 1, 0])
        self.assertEqual(sync.item()["raw"]["ret"], {"background": False, "task-id": None})
        self.assertEqual(async_move.renamed, ("report (2).txt",))
        self.assertEqual(async_move.changed, ("target", "source"))
        for name in ("move-untracked", "copy-untracked"):
            self.assertEqual(CASES[name].item()["raw"]["ret"], {"background": True, "task-id": None})
            self.assertEqual(CASES[name].item()["request"][-2:], [0, 0])
        self.assertEqual(CASES["copy-collision"].changed, ("target",))
        self.assertEqual(fx.WRITES["after_c_handoff"][0].changed, ("source", "target"))

    def test_failure_waits_through_monotonic_progress_and_counts_only_one_terminal(self):
        tx = CASES["failed-publish"]
        session = object.__new__(fx.Session)
        session.api, session.phase, session.cases = API, "steps", []
        session.state = SimpleNamespace(symbols={tx.task[1:]: TASK})

        def frame(counters=None):
            item = tx.status(running=counters is not None, counters=counters)
            return [dict(text=fx.first.compact(item["raw"]), typed=item["python"], window=[100, 100])]

        with patch.object(fx.time, "sleep"):
            session.call = Mock(side_effect=[frame((0, 0)), frame((0, 1)), frame((1, 1)), frame()])
            task, window, polls = session.wait_failure(tx, float("inf"))
            self.assertEqual(session.call.call_count, 4)
            self.assertEqual(task, tx.status()["raw"]["ret"])
            self.assertEqual(window, [100, 100])
            self.assertEqual([(p["done"], p["total"]) for p in polls], [(0, 0), (0, 1), (1, 1)])
            self.assertEqual(len(session.cases), 1)
            for bad in ((0, 1), (1, 2), (1, 0)):
                session.call = Mock(side_effect=[frame((1, 1)), frame(bad)])
                with self.subTest(counters=bad), self.assertRaisesRegex(ValueError, "进度"):
                    session.wait_failure(tx, float("inf"))
            with self.assertRaisesRegex(ValueError, "未等到失败终态"):
                session.wait_failure(tx, 0)

    def test_task_cannot_be_reused_or_malformed(self):
        session = object.__new__(fx.Session)
        session.state = SimpleNamespace(symbols={})
        tx = CASES["cancel-move"]
        call = {"text": json.dumps({"ret": {"task-id": TASK}})}
        session.capture(tx, call)
        self.assertEqual(session.state.symbols[tx.task[1:]], TASK)
        for other in (call, {"text": '{"ret":{"task-id":null}}'}):
            with self.assertRaises(ValueError):
                session.capture(CASES["empty-name"], other)

    def test_cancel_requires_observed_lease_and_both_progress_counters(self):
        session = object.__new__(fx.Session)
        session.api, session.phase, session.cases, session.frames = API, "steps", [], []
        session.server = Mock(evidence={"pid": 2})
        tx = CASES["cancel-move"]
        items = [tx.item(), tx.status(True), fx.step("cancel", [fx.CANCEL, tx.task]),
                 fx.step("repeat", [fx.CANCEL, tx.task], -1)]
        symbols = {"source": SOURCE, "target": DEST, tx.task[1:]: TASK}
        calls = []
        for item in items:
            request, raw, typed = fx.cc.substitute([item["request"], item["raw"], item["python"]], symbols)
            calls.append(dict(request=API.digest(request), text=fx.first.compact(raw), typed=typed))
        response = {"calls": calls, "lease_break": True}

        def run(result):
            session.state = SimpleNamespace(symbols={"source": SOURCE, "target": DEST})
            session.server.run.return_value = result
            session.cancel(tx, items[0])

        run(response)
        self.assertEqual(len(session.cases), 4)
        self.assertTrue(tx.status()["raw"]["ret"]["canceled"])
        self.assertFalse(tx.status()["raw"]["ret"]["failed"])
        with self.assertRaisesRegex(ValueError, "信号"):
            run({**response, "lease_break": False})
        for i, a, b in ((1, '"done":1', '"done":0'), (1, '"total":2', '"total":1'), (3, "-1", "0")):
            wrong = deepcopy(response)
            wrong["calls"][i]["text"] = calls[i]["text"].replace(a, b)
            with self.subTest(index=i, key=a), self.assertRaisesRegex(ValueError, "原文"):
                run(wrong)


class ObjectTest(unittest.TestCase):
    def setUp(self):
        self.state = object.__new__(fx.State)
        self.state.origin = SOURCE
        self.state.objects, self.state.unchecked = {}, set()
        self.data = fx.fx.SAMPLE.read_bytes()
        self.entry = dict(id=fx.fx.FILE, mode=0o100644, size=69, name="folder.txt", mtime=1797119000,
                          modifier=fx.v1.OWNER)
        self.block = fx.v1.sha1(self.data)
        for rid in (SOURCE, DEST):
            self.state.objects[fx.obj.key("blocks", rid, self.block)] = self.data
            self.state.objects[fx.obj.key("fs", rid, fx.fx.FILE)] = fx.v1.fs_bytes(fx.v1.file_object(self.data))

    def directory(self, rid, child):
        data = fx.v1.fs_bytes({"type": 3, "version": 1, "dirents": [child]})
        oid = fx.v1.sha1(data)
        self.state.objects[fx.obj.key("fs", rid, oid)] = data
        return oid

    def test_directory_preserves_mtime_changes_modifier_and_requires_destination_block(self):
        old = self.directory(SOURCE, self.entry)
        new = self.directory(DEST, dict(self.entry, modifier=fx.obj.WRITER))
        self.assertNotEqual(old, new)
        folder = dict(id=old, mode=0o40000, mtime=1797119001, name="nested")
        self.assertEqual(self.state.copy_entry(folder, "copied", DEST), dict(folder, name="copied", id=new))
        path = fx.obj.key("blocks", DEST, self.block)
        del self.state.objects[path]
        for data in (None, b"corrupt"):
            if data:
                self.state.objects[path] = data
            with self.assertRaisesRegex(ValueError, "blocks"):
                self.state.copy_entry(folder, "copied", DEST)

    def test_empty_file_is_reserialized_and_empty_directory_stays_zero(self):
        entry = dict(self.entry, id=fx.v1.ZERO, size=0)
        with self.assertRaisesRegex(ValueError, "fs"):
            self.state.copy_entry(entry, "empty", DEST)
        oid = fx.v1.sha1(fx.EMPTY)
        self.state.objects[fx.obj.key("fs", DEST, oid)] = fx.EMPTY
        self.assertEqual(self.state.copy_entry(entry, "empty", DEST)["id"], oid)
        folder = dict(id=fx.v1.ZERO, mode=0o40000, mtime=1, name="folder")
        self.assertEqual(self.state.copy_entry(folder, "copy", DEST)["id"], fx.v1.ZERO)

    def test_wrong_parent_rejected_even_when_commit_id_matches(self):
        commit = fx.create.initial_commit(DEST, fx.v1.ZERO, "personal", "desc", 100)
        commit.update(creator_name=fx.obj.WRITER, parent_id="f" * 40)
        head = commit["commit_id"] = fx.v1.commit_id(json.dumps(commit).encode())
        self.state.templates = {"target": commit}
        self.state.views = {"target": dict(repo=DEST, head="d" * 40)}
        self.state.files = {}
        self.state.receive({fx.obj.key("commits", DEST, head): json.dumps(commit).encode().hex()})
        with self.assertRaisesRegex(ValueError, "父链"):
            self.state.publish_transfer("target", head, fx.v1.ZERO, "desc", [100, 100])


class SequencingTest(unittest.TestCase):
    def test_only_target_can_publish_first_and_stats_cannot_mix(self):
        def rows(version):
            return {name: [[i, rid, version, version] for i, rid in enumerate((DEST, SOURCE))]
                    for name in ("RepoInfo", "RepoSize", "Branch", "RepoFileCount")}

        before, after = rows(0), rows(1)
        state = SimpleNamespace(rows=after)
        commits = [dict(repo=rid, head=1) for rid in (DEST, SOURCE)]
        fx.immediate(before, before, state, commits, False)
        fx.immediate(before, after, state, commits, True)
        with self.assertRaises(ValueError):
            fx.immediate(before, before, state, commits, True)
        target_only = deepcopy(before)
        for name in ("Branch", "RepoInfo"):
            target_only[name][0] = after[name][0]
        fx.immediate(before, target_only, state, commits, False)
        premature = deepcopy(target_only)
        for table in ("RepoSize", "RepoFileCount"):
            premature[table][0] = after[table][0]
        for publish in (None, "Branch"):
            if publish:
                premature[publish][1] = after[publish][1]
            with self.subTest(source=publish), self.assertRaisesRegex(ValueError, "目标统计早于来源删除"):
                fx.immediate(before, premature, state, commits, False)
        premature["RepoInfo"][1] = after["RepoInfo"][1]
        fx.immediate(before, premature, state, commits, False)
        with self.assertRaises(ValueError):
            fx.immediate(before, target_only, state, list(reversed(commits)), False)
        for table in ("RepoSize", "RepoFileCount"):
            with self.subTest(table=table), self.assertRaises(ValueError):
                fx.immediate(before, {**after, table: before[table]}, state, commits, False)

    def test_original_pair_checked_before_invoking_candidate(self):
        candidate = Mock()
        with patch.object(fx, "prepare", return_value=SimpleNamespace(info={})), \
                patch.object(fx, "run_copy", return_value={"cases": []}) as run_copy, \
                patch.object(fx, "compare", side_effect=ValueError("C 自比失败")) as compare:
            with self.assertRaisesRegex(ValueError, "自比失败"):
                fx.run(API, "sqlite", candidate)
            self.assertEqual([call.args[-1] for call in run_copy.call_args_list], [None, None])
            run_copy.reset_mock()
            compare.side_effect = None
            self.assertTrue(fx.run(API, "mysql", candidate)["candidate_checked"])
            self.assertEqual([call.args[-1] for call in run_copy.call_args_list], [None, None, candidate])


if __name__ == "__main__":
    unittest.main()
