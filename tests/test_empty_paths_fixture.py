"""空文件与目录写入的原版行为、事件关联、统计时机和副本隔离。"""

from collections import Counter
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
    from . import empty_paths_fixture as fixture, read_rpc_matrix as rpc
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe):
            from . import first_file_probe
            with patch.dict(sys.modules, first_file_probe=first_file_probe):
                from . import repo_create_probe
                with patch.dict(sys.modules, repo_create_probe=repo_create_probe):
                    from . import empty_paths_probe as probe
else:
    import empty_paths_fixture as fixture
    import empty_paths_probe as probe
    import read_rpc_matrix as rpc

v1, first = fixture.v1, fixture.first
RID = "00000000-0000-4000-8000-000000000001"
START = 1700000000
API = SimpleNamespace(REVISION=fixture.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)))
STEPS = {s.name: s for phase in fixture.PHASES for s in fixture.plan(phase)}


def history():
    h = v1.History(RID)
    for t in range(START, START + 3):
        h.append([t, t], t, t, t)
    return fixture.History(h)


def intermediate(h, name, stamp):
    entry = {"id": v1.ZERO, "mode": 0o40000, "name": name, "mtime": stamp}
    entries = sorted([entry, *h.tree[()].values()], key=lambda e: e["name"], reverse=True)
    raw = v1.fs_bytes({"dirents": entries, "version": 1, "type": 3})
    oid = v1.sha1(raw)
    return f"fs/{RID}/{oid[:2]}/{oid[2:]}"


class PlanTest(unittest.TestCase):
    def test_methods_errors_and_noop(self):
        steps = [s for p in fixture.PHASES for s in fixture.plan(p)]
        self.assertEqual(len(steps), len(STEPS))
        self.assertEqual(Counter(s.method for s in steps), {
            first.POST: 2, fixture.EMPTY: 13, fixture.DIR: 10, fixture.PARENTS: 16,
        })
        self.assertEqual(Counter(s.expected().get("err_code") for s in steps), {None: 15, 503: 20, 500: 6})
        self.assertEqual([s.name for s in steps if not s.error and not s.path],
                         ["parents-file", "parents-empty", "parents-existing"])
        self.assertEqual(STEPS["dir-null"].request(RID), [fixture.DIR, "bad", "/", "new", None])
        self.assertEqual(STEPS["empty-on-dir"].expected(), {
            "ret": -1, "err_code": 503, "err_msg": "file already exists",
        })
        self.assertEqual([s.name for s in fixture.plan("takeover")], ["c-empty", "c-parents", "c-file"])
        for phase in ("restart", "verify"):
            self.assertEqual(list(fixture.plan(phase)), [])

    def test_full_history_and_object_counts(self):
        h = history()
        for phase in ("first", "takeover"):
            for i, step in enumerate(fixture.plan(phase)):
                stamp = START + 100 + i + (100 if phase == "takeover" else 0)
                if step.name == "parents-interior-slash":
                    h.intermediate("two", [stamp, stamp], [intermediate(h, "two", stamp)])
                if not step.path:
                    continue
                added = [intermediate(h, "团队", stamp)] if step.name == "parents" else []
                parent = h.head
                h.append_path(step, [stamp, stamp], stamp, [stamp] * step.path.count("/"), added)
                self.assertEqual(h.commits[-1]["parent_id"], parent)
                self.assertIsNone(h.commits[-1]["second_parent_id"])
            if phase == "first":
                self.assertEqual((h.size, len(h.entries)), (283, 5))
                self.assertEqual(h.head, "27c9476bc67cb0fdd927b784f59d4b277e17f0e2")
        self.assertEqual(h.head, "9d021f80dcb414f63b67b4b39e46ed39de67a29c")
        self.assertEqual((h.size, len(h.entries)), (300, 7))
        self.assertEqual(Counter(key.split("/")[0] for key in h.objects), {"fs": 38, "commits": 15, "blocks": 3})
        self.assertEqual(h.tree[("docs", "Café")]["é.txt"]["modifier"], fixture.WRITER)
        self.assertEqual(h.tree[("docs",)][""]["id"], v1.ZERO)
        self.assertEqual(h.tree[("docs",)]["."]["mode"], 0o40000)
        self.assertIn("de\u0301", h.tree[()])
        self.assertNotIn("dé", h.tree[()])
        self.assertNotIn("two", h.tree[()])
        self.assertIn('Added directory "团队/收件"', [c["description"] for c in h.commits])

    def test_intermediate_root_time_and_exactly_one_match(self):
        h = history()
        old = h.head
        paths = [intermediate(h, "two", t) for t in (10, 11)]
        for window, added in (([11, 12], paths[:1]), ([10, 11], []), ([10, 11], paths)):
            with self.assertRaisesRegex(ValueError, "中间根"):
                h.intermediate("two", window, added)
        h.intermediate("two", [10, 11], paths[:1])
        self.assertEqual(h.head, old)
        self.assertEqual(json.loads(h.objects[paths[0]])["dirents"][0]["id"], v1.ZERO)
        self.assertNotIn("two", h.tree[()])

    def test_directory_and_leaf_seconds(self):
        h = history()
        for times in ([12, 13], [13, 11], [11, 9], [11.0, 10], [11]):
            with self.assertRaisesRegex(ValueError, "窗口"):
                h.append_path(STEPS["dir-nfc"], [10, 12], 12, times, [])
        h.append_path(STEPS["dir-nfc"], [10, 12], 12, [11, 10], [])
        self.assertEqual(h.tree[()]["docs"]["mtime"], 11)
        self.assertEqual(h.tree[("docs",)]["Café"]["mtime"], 10)

    def test_dangling_root_is_mandatory_even_after_restart(self):
        h = history()
        key = intermediate(h, "two", 10)
        h.intermediate("two", [10, 10], [key])
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "seafile-data/storage"
            for name, data in h.objects.items():
                file = storage / name
                file.parent.mkdir(exist_ok=True, parents=True)
                file.write_bytes(zlib.compress(data) if name.startswith("fs/") else data)
            other = storage / "commits/system/ab/cd"
            other.parent.mkdir(parents=True)
            other.write_bytes(b"template")
            template = h.verify(root)
            (storage / key).unlink()
            with self.assertRaisesRegex(ValueError, "缺少"):
                h.verify(root, template)


class PublicationTest(unittest.TestCase):
    def setUp(self):
        self.h = history()
        self.rows = {
            "Branch": [[2, RID, "master", self.h.head]],
            "RepoInfo": [[2, RID, v1.NAME, START + 2, 1, 0, v1.OWNER, 1, None]],
            "RepoSize": [[1, RID, 14, self.h.head]],
            "RepoFileCount": [[1, RID, 1]],
        }
        self.session = SimpleNamespace(rows=self.rows, history=self.h, stats={}, probe=Mock())
        self.h.append_path(STEPS["dir-nfc"], [10, 12], 12, [11, 10], [])

    def test_directory_leaves_previous_size_head(self):
        pending, expected = fixture.publication(self.rows, self.h, False)
        self.assertEqual(expected, pending)
        self.assertEqual(expected["RepoInfo"][0][6:], [fixture.WRITER, 1, None])
        self.assertEqual(expected["RepoSize"], self.rows["RepoSize"])
        for table, pos, bad in (("RepoSize", 3, self.h.head), ("RepoInfo", 7, 0),
                                ("RepoInfo", 6, v1.OWNER), ("Branch", 3, "old")):
            changed = deepcopy(expected)
            changed[table][0][pos] = bad
            with self.assertRaisesRegex(ValueError, "统计"):
                fixture.Session.settle(self.session, STEPS["dir-nfc"], changed)
        fixture.Session.settle(self.session, STEPS["dir-nfc"], expected)
        self.assertFalse(self.session.stats["dir-nfc"]["scheduled"])
        self.session.probe.assert_not_called()

    def test_empty_file_advances_count_and_size_head_atomically(self):
        _, before = fixture.publication(self.rows, self.h, False)
        step = STEPS["empty-nfc"]
        self.h.append_path(step, [13, 14], 14, [14, 14, 13], [])
        pending, expected = fixture.publication(before, self.h, True)
        self.session.rows = before
        self.session.probe.return_value = ([], expected)
        self.assertEqual(expected["RepoSize"], [[1, RID, 14, self.h.head]])
        self.assertEqual(expected["RepoFileCount"], [[1, RID, 2]])
        for table in ("RepoSize", "RepoFileCount"):
            with self.assertRaisesRegex(ValueError, "统计"):
                fixture.Session.settle(self.session, step, {**pending, table: expected[table]})
        with patch.object(fixture.time, "monotonic", side_effect=[0, 31]), self.assertRaises(TimeoutError):
            fixture.Session.settle(self.session, step, pending)
        with patch.object(fixture.time, "sleep"):
            fixture.Session.settle(self.session, step, pending)
        self.assertEqual(self.session.rows, expected)
        self.assertTrue(self.session.stats[step.name]["converged"])
        self.assertFalse(self.session.stats[step.name]["immediate"])

    def test_auto_event_content_order_decoding_and_time(self):
        msg = {"msg_type": "repo-update", "repo_id": RID, "commit_id": self.h.head}

        def check(content, stamp=13, decoded=None):
            raw = {"ret": {"content": content, "ctime": stamp}}
            call = {"text": first.compact(raw), "request": fixture.POP, "typed": decoded or raw, "window": [15, 15]}
            return fixture.event(API, [], "dir-nfc", call, self.h, [10, 14])

        self.assertEqual(check(json.dumps(msg)), 13)
        for bad in (first.compact(msg), json.dumps(dict(reversed(msg.items()))),
                    json.dumps({**msg, "commit_id": v1.ZERO}), json.dumps({**msg, "repo_id": "other"})):
            with self.assertRaisesRegex(ValueError, "字段"):
                check(bad)
        for stamp in (11, 15, 13.0):
            with self.assertRaisesRegex(ValueError, "时间"):
                check(json.dumps(msg), stamp)
        with self.assertRaisesRegex(ValueError, "解码"):
            check(json.dumps(msg), decoded={"ret": {"content": "", "ctime": 13}})


class ReplayTest(unittest.TestCase):
    def test_write_probe_reports_additions_and_forbids_replacement(self):
        payload = {"requests": [STEPS["dir-nfc"].request(RID)]}
        with patch.object(probe.rpc, "run", side_effect=lambda _: {"calls": []}) as run:
            with patch.object(probe, "objects", side_effect=[{"a": "old"}, {"a": "old", "b": "new"}]):
                self.assertEqual(probe.run(payload)["added"], ["b"])
                run.assert_called_once_with(payload)
            for after in ({}, {"a": "other"}):
                with patch.object(probe, "objects", side_effect=[{"a": "old"}, after]):
                    with self.assertRaisesRegex(ValueError, "覆盖"):
                        probe.run(payload)
            with self.assertRaisesRegex(ValueError, "单次"):
                probe.run({"requests": payload["requests"] * 2})

    def test_both_c_copies_must_agree_before_candidate(self):
        candidate = Mock()
        seed = SimpleNamespace(info={"process": {"container": "seed"}})

        def copy(index, name="ok"):
            return {"processes": [{"container": str(index)}], "input_sha256": "same", "cases": [{"name": name}]}

        with patch.object(first, "prepare", return_value=seed):
            with patch.object(fixture, "run_copy", side_effect=[copy(1), copy(2, "wrong")]) as run:
                with self.assertRaisesRegex(ValueError, "副本"):
                    fixture.run(API, "sqlite", candidate)
                self.assertEqual([c.args[3] for c in run.call_args_list], [None, None])
            with patch.object(fixture, "run_copy", side_effect=[copy(1), copy(2), copy(3)]) as run:
                result = fixture.run(API, "sqlite", candidate)
                self.assertTrue(result["candidate_checked"])
                self.assertEqual([c.args[3] for c in run.call_args_list], [None, None, candidate])


if __name__ == "__main__":
    unittest.main()
