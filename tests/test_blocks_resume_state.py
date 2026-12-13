"""离线验证按块、临时文件、重启和分支检查的反例。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

fixture = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("blocks_resume_fixture.py"))))
state = fixture.state
plan = fixture.plans.plan()
steps = {s["name"]: s for phase in fixture.PHASES for s in plan[phase]}
RID = "ab32c7c1-b807-46d5-b25a-b14820df16db"
KEY = "cluster-shared/resume.txtA1b2c3"


def partial(prefix=b"1234", stamp="1695809905"):
    return {KEY: {"sha256": hashlib.sha256(prefix).hexdigest(), "size": len(prefix), "mode": 0o600, "mtime": stamp}}


def view(mysql=False):
    result = state.State.__new__(state.State)
    result.history = state.History(RID)
    result.history.save(10, "Created library")
    result.temp, result.prefix = {}, None
    result.rows = {state.TABLE: [], "RepoSize": [], "RepoFileCount": []}
    result.keys = {k: 1 for k in result.rows} if mysql else {}
    return result


class BlocksResumeState(unittest.TestCase):
    def test_checkpoints_include_each_post_and_offset(self):
        batches = [batch for phase in fixture.PHASES for batch in fixture.batches(plan[phase])]
        self.assertEqual(len(batches), 37)
        self.assertEqual([s for b in batches for s in b], list(steps.values()))
        for batch in batches:
            self.assertFalse(any("writes" in s or s.get("rpc", [None])[0] in (fixture.plans.SYNC, fixture.plans.OFFSET)
                                 for s in batch[:-1]))
        self.assertEqual(sum(bool(s.get("writes")) for s in steps.values()), 7)
        self.assertNotIn(state.TABLE, runpy.run_path(str(Path(__file__).with_name(
            "multipart_fixture.py")))["rows"].first.TABLES)

    def test_unpublished_raw_blocks_and_stats(self):
        item = view(True)
        h = item.history
        before = h.head
        item.transition(steps["raw-block-upload-with-repeat"], {})
        item.init_stats()
        self.assertEqual(item.rows["RepoSize"], [[1, RID, 0, before]])
        self.assertEqual(item.rows["RepoFileCount"], [[1, RID, 0]])
        self.assertEqual(list(h.block_bytes().values()), [b"first block\n"])
        self.assertEqual(h.head, before)
        with self.assertRaises(ValueError):
            item.check_disk({"temp": {}, "blocks": {}})
        bad = deepcopy(steps["raw-second-block-upload"])
        bad["http"]["multipart"][0]["text"] += "modified"
        with self.assertRaises(ValueError):
            h.raw(bad)

    def test_commit_and_update_share_storage_without_losing_history(self):
        h = view().history
        record = {"window": [11, 14], "files": {"blocks.txt": {"mtime": 11}}}
        h.raw(steps["raw-block-upload-with-repeat"])
        commit = steps["commit-existing-blocks"]
        with self.assertRaises(ValueError):
            h.publish(commit, record, 11)
        h.raw(steps["raw-second-block-upload"])
        changed = deepcopy(commit)
        field = next(p for p in changed["http"]["multipart"] if p["name"] == "blockids")
        field["text"] = json.dumps(json.loads(field["text"])[::-1])
        with self.assertRaises(ValueError):
            h.publish(changed, record, 11)
        h.publish(commit, record, 11)
        self.assertEqual(h.entries[0]["id"], "5b80ae5f4697e7a1987e35a33b813d6777f5aa48")
        parent = h.head
        h.publish(steps["update-with-existing-block"], record, 12)
        self.assertEqual(h.entries[0]["id"], "233a930c8745160f6d5b036a512e17d0351898d9")
        self.assertEqual(h.commits[-1]["description"], 'Added "blocks.txt"')
        self.assertEqual(h.commits[-1]["parent_id"], parent)
        self.assertEqual((h.size, len(h.block_bytes())), (12, 2))

    def test_legacy_mtime_reset_advances_only_mysql_counter(self):
        for mysql in (True, False):
            item = view(mysql)
            item.transition(steps["first-chunk-old-mtime"], partial(b"old1", "1695809904"))
            item.transition(steps["offset-resets-on-mtime-change"], {})
            self.assertEqual(item.rows[state.TABLE], [])
            item.transition(steps["first-chunk-new-mtime"], partial())
            self.assertEqual(item.rows[state.TABLE], [[2 if mysql else 1, RID, "/resume.txt",
                                                      "/tmp/seaf/seafile-data/httptemp/" + KEY]])
            item.transition(steps["client-interrupts-last-chunk"], partial())
            bad = deepcopy(steps["finish-upload"])
            bad["writes"][0]["text"] = "56781234"
            with self.assertRaises(ValueError):
                item.transition(bad, {})
            item.transition(steps["finish-upload"], {})
            self.assertEqual(item.rows[state.TABLE], [])

    def test_partial_checks_bytes_mode_mtime_and_path(self):
        for k, val in (("mode", 0o644), ("size", 3), ("mtime", None), ("sha256", "0" * 64)):
            bad = partial()
            bad[KEY][k] = val
            with self.assertRaises(ValueError):
                view().transition(steps["first-chunk-new-mtime"], bad)
        for key in ("tmp/resume.txtA1b2c3", KEY + "/", KEY.replace("resume", "other")):
            with self.assertRaises(ValueError):
                view().transition(steps["first-chunk-new-mtime"], {key: partial()[KEY]})

    def test_restart_never_repairs_changed_file_or_wrong_attribute(self):
        files = state.files
        with TemporaryDirectory() as tmp:
            data = Path(tmp)
            dest = data / "httptemp" / KEY
            dest.parent.mkdir(parents=True)
            dest.write_bytes(b"5678")
            dest.chmod(0o600)
            with self.assertRaises(ValueError):
                files.temporary(data, partial())
            dest.write_bytes(b"1234")
            with patch.object(files.os, "listxattr", return_value=[files.ATTR], create=True), \
                    patch.object(files.os, "getxattr", return_value=b"1695809904", create=True), \
                    patch.object(files.os, "setxattr", create=True) as write:
                with self.assertRaises(ValueError):
                    files.temporary(data, partial())
                write.assert_not_called()

    def test_wrong_block_path_or_byte_is_detected(self):
        files = state.files
        with TemporaryDirectory() as tmp:
            content = b"first block\n"
            oid = hashlib.sha1(content).hexdigest()
            data = Path(tmp)
            path = data / "storage/blocks" / RID / oid[:2] / oid[2:]
            path.parent.mkdir(parents=True)
            path.write_bytes(content)
            self.assertEqual(files.blocks(data, RID), {oid: hashlib.sha256(content).hexdigest()})
            path.write_bytes(content + b"x")
            with self.assertRaises(ValueError):
                files.blocks(data, RID)
