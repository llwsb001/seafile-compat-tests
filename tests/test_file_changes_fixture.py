"""删除、改名与接管的确定性历史，以及不能被当前目录回读掩盖的反例。"""

from collections import Counter
from copy import deepcopy
from dataclasses import replace
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

if __package__:
    from . import file_changes_fixture as fixture, read_rpc_matrix as rpc
else:
    import file_changes_fixture as fixture
    import read_rpc_matrix as rpc

paths, v1 = fixture.paths, fixture.v1
RID = "00000000-0000-4000-8000-000000000001"
START = 1700000000
STEPS = {s.name: s for phase in paths.PHASES for s in fixture.plan(phase)}
API = SimpleNamespace(canonical=rpc.canonical, digest=lambda obj: rpc.sha(rpc.canonical(obj)))


def history(stop):
    seed = v1.History(RID)
    for t in range(START, START + 3):
        seed.append([t, t], t, t, t)
    h = fixture.History(seed)
    for phase in ("first", "takeover"):
        for i, step in enumerate(fixture.plan(phase)):
            if not step.publishes:
                continue
            stamp = START + 100 + i + (100 if phase == "takeover" else 0)
            directories, timed = h.plan_tree(step)
            added = []
            if step.name == "mkdir-parents":
                team = {"id": v1.ZERO, "mode": 0o40000, "name": "team", "mtime": stamp}
                entries = paths.ordered({**h.tree[()], "team": team})
                oid = v1.sha1(v1.fs_bytes({"type": 3, "version": 1, "dirents": entries}))
                added = [f"fs/{RID}/{oid[:2]}/{oid[2:]}"]
            parent = h.head
            h.append_path(step, [stamp, stamp], stamp, [stamp] * len(timed), added)
            if directories != h.tree.keys() or h.commits[-1]["parent_id"] != parent:
                raise AssertionError(step.name)
            if step.name == stop:
                return h
    raise KeyError(stop)


class FileChangesTest(unittest.TestCase):
    def test_frozen_requests_and_idempotence(self):
        writes = {fixture.DELETE, fixture.BATCH, fixture.RENAME}
        source = {name: req for name, req in fixture.frozen().items() if req[0] in writes}
        self.assertEqual(len(source), 5)
        for name, request in source.items():
            self.assertEqual(STEPS[name].request("$repo"), request)
        self.assertNotIn("seafile_move_file", {s.method for s in STEPS.values()})
        self.assertEqual(STEPS["delete-missing-parent"].expected(), {"ret": -1})
        self.assertEqual(STEPS["delete-malformed"].expected()["err_code"], 500)
        for name in ("batch-malformed", "batch-empty-path", "delete-after-rename", "rename-same-nfc"):
            self.assertFalse(STEPS[name].publishes)
            self.assertEqual(STEPS[name].expected(), {"ret": 0})
        with patch.object(Path, "read_bytes", return_value=b"{}"):
            with self.assertRaisesRegex(ValueError, "冻结"):
                fixture.frozen()

    def test_rename_retains_file_metadata_and_directory_history(self):
        h, renamed = history("inside"), history("rename-real")
        self.assertEqual(h.tree[("docs", "archive")], renamed.tree[("docs", "资料")])
        self.assertEqual(h.tree[()]["docs"]["mtime"], renamed.tree[()]["docs"]["mtime"])
        self.assertEqual(renamed.tree[("docs",)]["Café.txt"],
                         {**h.tree[("docs",)]["z-已有.txt"], "name": "Café.txt"})
        self.assertEqual(renamed.commits[-1]["creator_name"], paths.WRITER)
        self.assertEqual(renamed.tree[("docs",)]["Café.txt"]["modifier"], v1.OWNER)
        self.assertTrue(h.objects.items() <= renamed.objects.items())
        with self.assertRaisesRegex(ValueError, "覆盖"):
            h.append_path(replace(STEPS["rename-real"], renamed="archive"), [20, 21], 20, [], [])

    def test_delete_order_and_batch_direct_parents_only(self):
        step = STEPS["delete-many"]
        for stamps in ([12], [13, 12], [11, 14], [10, 12], [11.0, 12]):
            with self.assertRaisesRegex(ValueError, "窗口"):
                history("rename-real").append_path(step, [11, 14], 13, stamps, [])
        h = history("rename-real")
        h.append_path(step, [11, 14], 13, [11, 12], [])
        self.assertEqual(h.tree[("team",)]["incoming"]["mtime"], 11)
        self.assertEqual(h.tree[()]["team"]["mtime"], 12)
        self.assertEqual(list(h.tree[("team", "incoming")]), ["keep.txt"])
        h = history("batch-absent")
        self.assertEqual(h.commits[-1]["root_id"], h.commits[-2]["root_id"])
        self.assertNotEqual(h.head, h.commits[-2]["commit_id"])
        old_team = h.tree[()]["team"]["mtime"]
        h.append_path(STEPS["batch-cross"], [11, 14], 13, [11, 12], [])
        self.assertEqual(h.tree[()]["docs"]["mtime"], 11)
        self.assertEqual(h.tree[("team",)]["incoming"]["mtime"], 12)
        self.assertEqual(h.tree[()]["team"]["mtime"], old_team)
        self.assertEqual((len(h.entries), h.size), (2, 14))

    def test_empty_root_preserves_original_objects_and_reuses_the_block(self):
        h = history("batch-empty-root")
        self.assertEqual(h.commits[-1]["root_id"], v1.ZERO)
        self.assertEqual(h.tree, {(): {}})
        self.assertEqual((h.size, len(h.entries)), (0, 0))
        restored = history("restore-file")
        self.assertTrue(h.objects.items() <= restored.objects.items())
        self.assertEqual(Counter(k.split("/")[0] for k in restored.objects), {"commits": 7, "fs": 8, "blocks": 1})
        self.assertNotEqual(restored.head, h.commits[-2]["commit_id"])

    def test_full_history_and_c_handoff(self):
        h = history("batch-delete-from-repo-root-paths")
        self.assertEqual((len(h.entries), h.size), (1, 14))
        self.assertEqual(h.tree[()]["outgoing"]["id"], v1.ZERO)
        self.assertEqual(h.head, "b83f83839624054dc0387b46ac1c4ea4c97f655d")
        final = history("c-file")
        self.assertTrue(h.objects.items() <= final.objects.items())
        self.assertEqual(final.head, "50a88720c4e40e4b8bbe710644f47048c14e9e3e")
        self.assertEqual((len(final.entries), final.size), (3, 31))
        self.assertEqual(Counter(k.split("/")[0] for k in final.objects), {"commits": 29, "fs": 61, "blocks": 3})
        self.assertEqual(final.tree[("outgoing",)]["handoff.txt"]["id"], v1.ZERO)

    def test_reject_missing_deleted_data_and_rewritten_parent(self):
        h = history("c-file")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "seafile-data/storage"
            for key, data in h.objects.items():
                file = storage / key
                file.parent.mkdir(exist_ok=True, parents=True)
                file.write_bytes(zlib.compress(data) if key.startswith("fs/") else data)
            other = storage / "commits/template/ab/cd"
            other.parent.mkdir(parents=True)
            other.write_bytes(b"system")
            template = h.verify(root)
            content = v1.FILES[1][1]
            for kind, oid in (("blocks", v1.sha1(content)), ("fs", v1.sha1(v1.fs_bytes(v1.file_object(content))))):
                file = storage / kind / RID / oid[:2] / oid[2:]
                original = file.read_bytes()
                file.unlink()
                with self.assertRaisesRegex(ValueError, "缺少"):
                    h.verify(root, template)
                file.write_bytes(original)
            c = next(c for c in h.commits if c["description"] == 'Deleted "absent"')
            oid = c["commit_id"]
            file = storage / "commits" / RID / oid[:2] / oid[2:]
            file.write_bytes(json.dumps({**c, "parent_id": h.commits[0]["commit_id"]}, ensure_ascii=False).encode())
            with self.assertRaisesRegex(ValueError, "父链"):
                h.verify(root, template)

    def test_idempotent_delete_advances_statistics_without_advancing_branch(self):
        h = history("rename-real")
        rows = {
            "Branch": [[2, RID, "master", h.head]],
            "RepoInfo": [[2, RID, v1.NAME, h.commits[-1]["ctime"], 1, 0, paths.WRITER, 1, None]],
            "RepoSize": [[1, RID, h.size, h.commits[-3]["commit_id"]]],
            "RepoFileCount": [[1, RID, len(h.entries)]],
        }
        expected = deepcopy(rows)
        expected["RepoSize"][0][3] = h.head
        s = SimpleNamespace(history=h, rows=rows, stats={}, probe=Mock(return_value=([], expected)))
        step = STEPS["delete-after-rename"]
        with patch.object(paths.time, "sleep"):
            paths.Session.settle(s, step, rows)
        self.assertEqual(s.rows, expected)
        self.assertFalse(s.stats[step.name]["immediate"])
        bad = deepcopy(expected)
        bad["Branch"][0][3] = h.commits[-2]["commit_id"]
        with self.assertRaisesRegex(ValueError, "统计"):
            paths.Session.settle(s, step, bad)

    def test_failed_delete_cannot_leave_rows_or_objects(self):
        step = STEPS["delete-malformed"]
        server = Mock(evidence={"pid": 42})
        s = SimpleNamespace(history=history("post-dir"), server=server, db=None, api=API,
                            rows={}, cases=[], frames=[], drained=Mock())
        for rows, added, message in (({"other": []}, [], "业务表"), ({}, ["fs/extra"], "新增对象")):
            server.run.return_value = {
                "calls": [{"request": API.digest(step.request(RID)), "text": fixture.first.compact(step.expected()),
                           "typed": {"error": fixture.BAD_LIST[1]}}],
                "rows": rows, "added": added,
            }
            with self.assertRaisesRegex(ValueError, message):
                paths.Session.write(s, step)


if __name__ == "__main__":
    unittest.main()
