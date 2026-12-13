"""对上传回放的写入断言做反例检查，离线运行。"""

from copy import deepcopy
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
import zlib

fixture = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("multipart_fixture.py"))))
state, phases = fixture.rows, fixture.PHASES
plan = fixture.plans.plan()
steps = {step["name"]: step for phase in phases for step in plan[phase]}


def created():
    history = state.History("ab32c7c1-b807-46d5-b25a-b14820df16db")
    history.save(10, "Created library")
    return history


class MultipartState(unittest.TestCase):
    def test_every_write_has_a_database_checkpoint(self):
        batches = [batch for phase in phases for batch in fixture.batches(plan[phase])]
        self.assertEqual([step["name"] for batch in batches for step in batch], list(steps))
        self.assertEqual(len(batches), 26)
        self.assertEqual(sum("writes" in b[-1] for b in batches), 23)
        self.assertEqual(sum(bool(b[-1].get("writes")) for b in batches), 9)
        for batch in batches:
            self.assertFalse(any("writes" in s or "inspect" in s for s in batch[:-1]))

    def test_commit_and_entries_have_different_rename_rules(self):
        h = created()
        for n, name in enumerate(("upload-first-file", "duplicate-file-is-renamed",
                                  "upload-empty-and-unicode-in-one-ajax-call")):
            parent = h.head
            h.publish(steps[name], {"window": [11, 13]}, 11 + n)
            self.assertEqual(h.commits[-1]["parent_id"], parent)
        self.assertEqual(h.commits[2]["description"], 'Added "memo.txt".')
        self.assertEqual(h.commits[3]["description"], 'Added "中文.txt" and 1 more files.')
        self.assertEqual([e["name"] for e in h.entries], ["中文.txt", "memo.txt", "memo (1).txt", "empty.txt"])
        self.assertEqual((h.size, h.entries[-1]["id"]), (39, state.v1.ZERO))
        files = {e["name"]: {k: e[k] for k in ("id", "size", "mtime")} for e in h.entries}
        h.check_view(h.head, files)
        with self.assertRaises(ValueError):
            h.check_view(parent, files)
        for key in ("id", "size", "mtime"):
            altered = deepcopy(files)
            altered["中文.txt"][key] = None
            with self.assertRaises(ValueError):
                h.check_view(h.head, altered)

    def test_c_handoff_clock_cannot_exceed_request_or_commit(self):
        record = {"window": [12, 14], "files": {"memo.txt": {"mtime": 13}}}
        step = steps["c-updates-same-file"]
        for stamp in (11, 12, 15):
            with self.assertRaises(ValueError):
                created().publish(step, record, stamp)
        h = created()
        h.publish(step, record, 13)
        self.assertEqual(h.commits[-1]["description"], 'Modified "memo.txt"')
        self.assertEqual(h.entries[0]["mtime"], 13)

    def test_parent_bytes_and_extra_blocks_checked_even_for_valid_ids(self):
        h = created()
        h.publish(steps["upload-first-file"], {"window": [11, 12]}, 12)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "seafile-data/storage"
            for key, data in h.objects.items():
                path = storage / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(zlib.compress(data) if key.startswith("fs/") else data)
            other = storage / "commits/other/aa/bb"
            other.parent.mkdir(parents=True)
            other.write_bytes(b"other")
            template = h.verify(root)
            block = storage / "blocks" / h.repo / "aa/bb"
            block.parent.mkdir(exist_ok=True)
            block.write_bytes(b"unreachable")
            with self.assertRaises(ValueError):
                h.verify(root, template)
            block.unlink()
            broken = json.dumps({**h.commits[-1], "parent_id": None}).encode()
            self.assertEqual(state.v1.commit_id(broken), h.head)
            (storage / "commits" / h.repo / h.head[:2] / h.head[2:]).write_bytes(broken)
            with self.assertRaises(ValueError):
                h.verify(root, template)

    def test_partial_statistics_are_never_a_valid_pending_state(self):
        expected = {"RepoSize": [[1, "repo", 15]], "RepoFileCount": [[1, "repo", 1]], "Branch": [1]}
        previous = {"RepoSize": [], "RepoFileCount": [], "Branch": [0]}
        self.assertEqual(state.settle(None, None, expected, expected, previous), 0)
        for field in expected:
            mixed = {**expected, field: previous[field]}
            with self.assertRaises(ValueError):
                state.settle(None, None, mixed, expected, previous)
