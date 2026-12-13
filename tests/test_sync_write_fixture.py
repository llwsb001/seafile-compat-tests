"""同步写入的宿主检查按请求推导对象、主键和发布副作用，不接受仅最终目录一致。"""

from copy import deepcopy
from pathlib import Path
import runpy
from types import SimpleNamespace
import unittest

mod = SimpleNamespace(**runpy.run_path(str(Path(__file__).with_name("sync_write_fixture.py"))))
state, plans = mod.state, mod.plans
spec = plans.plan()[plans.TRANSFER]
steps = {s["name"]: s for p in plans.PHASES for s in spec[p]}
api = SimpleNamespace(digest=lambda value: deepcopy(value))


def view(mysql=True):
    # 模拟停写空库。数据库和磁盘的实际导出由双端回放核对。
    result = state.State.__new__(state.State)
    result.sync = state.form.rows.sync
    result.s = spec["symbols"]
    rid = result.repo = result.s["repo"]
    result.head = result.s["base"]
    result.rows = {"Branch": [[1, rid, "master", result.head]], "RepoInfo": [[1, rid, "private", 1]],
                   "RepoSize": [], "RepoFileCount": []}
    result.objects, result.keys = {}, {}
    result.merge, result.window = None, None
    if mysql:
        result.rows[state.LAST] = []
        result.keys.update(LastGCID=7, RepoSize=4, RepoFileCount=2)
    return result


class WriteEvidence(unittest.TestCase):
    def test_explicit_verification_and_default_configuration_are_distinct(self):
        for db in ("sqlite", "mysql"):
            self.assertEqual(mod.config(db, plans.TRANSFER), mod.config(db, plans.CONFLICT)
                             + "verify_client_blocks_after_sync=true\n")

    def test_incomplete_frame_is_not_stored_and_retry_does_not_publish(self):
        v = view()
        base = v.head
        for name, count in (("left-put-commit", 1), ("reject-publication-without-fs", 1),
                            ("interrupted-fs-transfer", 2), ("retry-fs-transfer", 3),
                            ("empty-block-transfer", 3), ("missing-block-list", 3),
                            ("retry-commit-on-restart", 3), ("retry-fs-on-restart", 3),
                            ("left-put-block", 4), ("duplicate-left-block", 4)):
            v.receive(steps[name])
            self.assertEqual(len(v.objects), count)
            self.assertEqual(v.head, base)
            self.assertEqual(v.rows[state.LAST], [[7, v.repo, "token", None]])
        self.assertEqual(v.keys[state.LAST], 8)
        old = v.objects.copy()
        with self.assertRaises(ValueError):
            v.put("blocks", v.s["left_block_id"], b"different")
        self.assertEqual(v.objects, old)

    def test_only_successful_publications_consume_gc_records(self):
        for mysql in (False, True):
            v = view(mysql)
            v.receive(steps["left-put-commit"])
            first = v.publish("left", {})
            self.assertEqual(first["head"], v.s["left_commit_id"])
            self.assertEqual(first["count"], 1)
            if mysql:
                self.assertEqual(v.rows[state.LAST], [])
                with self.assertRaises(ValueError):
                    v.publish("merge", {})
            v.receive(steps["right-put-commit"])
            record = {"window": [100, 101], "merge": plans.expected_merge(v.s, 101)}
            merge = v.publish("merge", record)
            self.assertEqual(merge["count"], 2)
            self.assertEqual(merge["size"], v.s["left_size"] + v.s["right_size"])
            self.assertEqual(v.rows["Branch"][0][3], merge["head"])
            self.assertEqual(v.rows["RepoSize"][0][3], merge["head"])
            self.assertEqual(v.stable(api)["last_gc"], 0 if mysql else None)
            if mysql:
                self.assertEqual(v.keys, {"LastGCID": 9, "RepoSize": 5, "RepoFileCount": 3})

    def test_merge_is_checked_before_normalizing_time_and_id(self):
        v = view(False)
        v.publish("left", {})
        good = plans.expected_merge(v.s, 101)
        for changes in ({"ctime": 90}, {"parent_id": v.s["base"]}, {"second_parent_id": None},
                        {"creator_name": "unexpected"}, {"commit_id": v.head}, {"root_id": v.s["left_root_id"]}):
            with self.assertRaises(ValueError):
                v.publish("merge", {"window": [100, 101], "merge": {**good, **changes}})
        v.publish("merge", {"window": [100, 101], "merge": good})
        raw = deepcopy(v.rows)
        fixed = v.stable(api)
        self.assertEqual(v.rows, raw)
        self.assertEqual(fixed["rows_sha256"]["Branch"][0][3], "$merge")
        self.assertEqual(fixed["objects_sha256"]["$merge"]["second_parent_id"], v.s["right_commit_id"])

    def test_last_gc_row_must_reference_this_copy(self):
        rows = {"RepoUserToken": [], "RepoTokenPeerInfo": [], "LastGCID": [[1, "repo", "a" * 64, None]]}
        with self.assertRaises(ValueError):
            state.normalize(rows, {"token": "b" * 64})
        state.normalize(rows, {"token": "a" * 64})
        self.assertEqual(rows["LastGCID"][0][2], "token")

    def test_each_write_ends_a_batch_before_any_later_write(self):
        for name, profile in plans.plan().items():
            batches = [b for p in plans.PHASES for b in plans.batches(profile[p])]
            self.assertEqual(len(batches), 33 if name == plans.TRANSFER else 12)
            for batch in batches:
                for step in batch[:-1]:
                    self.assertNotIn(step.get("http", {}).get("method"), ("PUT", "POST"))
                    self.assertNotEqual(step.get("rpc", [None])[0], plans.ISSUE)
