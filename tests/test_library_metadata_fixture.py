"""元数据夹具的负对照。只使用临时数据库与冻结副本。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import library_metadata_fixture as fixture
else:
    import library_metadata_fixture as fixture

model, rpc, fx = fixture.model, fixture.rpc, fixture.fx
API = SimpleNamespace(REVISION=fixture.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())


class MetadataTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        fx.share.data.restore_files(self.root, "granted")
        rows, _, counters = fx.sql.stopped(API, self.root, None)
        symbols = fixture.plan_for("sqlite")["symbols"]
        self.repo, self.other = symbols["origin"], symbols["other"]
        symbols["origin_head"] = fx.target(rows, "Branch", self.repo)[3]
        symbols["other_head"] = fx.target(rows, "Branch", self.other)[3]
        rows["RepoSize"].append([5, self.repo, 0, symbols["origin_head"]])
        self.parent = fx.commit(self.root, self.repo, symbols["origin_head"])
        self.seed = SimpleNamespace(root=self.root, rows=rows, counters=counters, info={"processes": [{"container": "seed"}]},
                                    history=SimpleNamespace(head=symbols["origin_head"], commits=[self.parent]))
        self.state = model.State(API, self.seed, symbols)

    def test_v6_reversed_arguments_and_frozen_input(self):
        for backend in ("sqlite", "mysql"):
            plan = fixture.plan_for(backend)
            self.assertEqual(plan["v6"], [fixture.SET, "other@example.test", self.other])
            self.assertEqual(len(plan["c_setup"]), 5)
        for hashes in (("", fixture.V6[1]), (fixture.V6[0], "")):
            with patch.object(fixture, "V6", hashes), self.assertRaisesRegex(ValueError, "摘要"):
                fixture.plan_for("sqlite")

    def test_case_only_and_no_owner_preserve_or_revoke_shares(self):
        for mysql in (True, False):
            rows = deepcopy(self.state.rows)
            counters = {"RepoOwner": 30} if mysql else {}
            rid = fixture.ORPHAN
            fx.sql.remove(rows, "RepoOwner", {rid})
            expected = 30 if mysql else 13
            model.transfer(rows, counters, rid, fixture.NEW)
            self.assertEqual(fx.target(rows, "RepoOwner", rid), [expected, rid, fixture.NEW])
            self.assertEqual(fx.target(rows, "SharedRepo", rid)[3:], [fx.share.READER, "r"])
            before = deepcopy(rows)
            model.transfer(rows, counters, rid, fixture.NEW.lower())
            self.assertEqual(before, rows)
            model.transfer(rows, counters, rid, fixture.NEW)
            self.assertEqual(fx.target(rows, "RepoOwner", rid), [expected + 1, rid, fixture.NEW])
            self.assertFalse(any(r[1] == rid for t in ("SharedRepo", "RepoGroup") for r in rows[t]))
            if mysql:
                self.assertEqual(counters, {"RepoOwner": expected + 2})

    def test_direct_virtual_detach_and_origin_removal_differ(self):
        view = fx.share.DOCS
        for direct in (True, False):
            rows = deepcopy(self.state.rows)
            rows["VirtualRepo"] = [fx.target(rows, "VirtualRepo", view)]
            model.transfer(rows, {}, view if direct else fx.share.ORIGIN, fixture.NEW)
            self.assertFalse(rows["VirtualRepo"])
            self.assertFalse(any(r[1] == view for t in ("SharedRepo", "RepoGroup") for r in rows[t]))
            for table in ("Repo", "Branch", "RepoHead", "RepoSize", "RepoOwner", "RepoInfo"):
                self.assertEqual(any(r[1] == view for r in rows[table]), direct, table)
            self.assertEqual(any(r[1] == view for r in rows["GarbageRepos"]), not direct)
            self.assertEqual(fx.target(rows, "RepoFileCount", view), fx.target(self.state.rows, "RepoFileCount", view))

    def test_trigger_scope_and_cleanup(self):
        initial = fx.sql.stopped(API, self.root, None)
        model.faults(self.root, None)
        for sql, value in (("REPLACE INTO RepoOwner(repo_id,owner_id) VALUES (?,?)", model.REJECT),
                           ("UPDATE RepoInfo SET name=? WHERE repo_id=?", model.STALE)):
            params = [self.repo, value] if sql.startswith("REPLACE") else [value, self.repo]
            with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture"):
                fx.cc.seed_rows(self.root, None, {"seed": [{"sql": sql, "params": params}]})
        self.assertEqual(fx.sql.stopped(API, self.root, None)[0], initial[0])
        model.faults(self.root, None, remove=True)
        self.assertEqual(fx.sql.stopped(API, self.root, None), initial)

    def publish(self, name, user=None, stamp=20, *, collision=False):
        return self.state.publish(name, [fixture.EDIT, self.repo, name, None, user], [20, 21], stamp,
                                  collision=collision)

    def test_collision_keeps_first_bytes_parent_and_distinct_event(self):
        first = self.publish("one", "Editor")
        before = deepcopy(self.state.rows)
        files = self.state.files.copy()
        second = self.publish("two", "Editor", collision=True)
        self.assertEqual([first["head"], first["parent"]], [second["head"], second["parent"]])
        self.assertEqual(files, self.state.files)
        self.assertEqual(self.state.rows, before)
        self.assertEqual(fx.target(self.state.rows, "RepoInfo", self.repo)[2], "one")
        self.assertEqual(len(self.state.updates), 2)
        with self.assertRaisesRegex(ValueError, "碰撞"):
            self.publish("unexpected", "Editor")
        with self.assertRaisesRegex(ValueError, "碰撞"):
            self.publish("different-second", "Editor", stamp=21, collision=True)

    def test_rejected_summary_and_inherited_lowercase_author(self):
        old = deepcopy(self.state.rows)
        head = self.publish(model.STALE, "Editor@Example.Test")["head"]
        self.assertEqual(self.state.rows["RepoInfo"], old["RepoInfo"])
        self.assertEqual(fx.target(self.state.rows, "Branch", self.repo)[3], head)
        self.assertEqual(self.state.commits[self.repo]["creator_name"], "Editor@Example.Test")
        self.publish("refresh")
        self.assertEqual(self.state.commits[self.repo]["creator_name"], "editor@example.test")
        self.assertEqual(self.state.commits[self.repo]["parent_id"], head)
        self.assertEqual(self.state.rows["RepoSize"], old["RepoSize"])
        for bad in (0, 19, 22, True, 20.0):
            with self.assertRaisesRegex(ValueError, "时间"):
                self.publish("bad", stamp=bad)

    def test_wrong_primary_key_or_summary_time_is_not_normalized_away(self):
        self.publish("published")
        self.state.check_rows(API, self.state.rows, "ok")
        for table, column in (("RepoOwner", 0), ("RepoInfo", 3), ("Branch", 3), ("RepoSize", 3)):
            rows = deepcopy(self.state.rows)
            fx.target(rows, table, self.repo)[column] = -1
            with self.assertRaisesRegex(ValueError, table):
                self.state.check_rows(API, rows, "negative")

    def test_recomputed_id_alone_cannot_verify_parent_or_name(self):
        update = self.publish("published")
        obj = self.state.commits[self.repo]
        head = update["head"]
        path = self.root / "seafile-data/storage/commits" / self.repo / head[:2] / head[2:]
        path.parent.mkdir(exist_ok=True)
        path.write_bytes(model.encoded(obj))
        with patch.object(fx.sql, "stopped", return_value=(self.state.rows, "schema", {})):
            self.state.export(API, self.root, None, "schema", [])
            for key in ("parent_id", "repo_name", "repo_desc"):
                bad = model.encoded({**obj, key: "wrong"})
                self.assertEqual(fx.v1.commit_id(bad), head)
                path.write_bytes(bad)
                with self.assertRaisesRegex(ValueError, "对象原字节"):
                    self.state.export(API, self.root, None, "schema", [])

    def test_events_require_exact_content_count_and_window(self):
        update = self.publish("event")
        message = json.dumps({"msg_type": "repo-update", "repo_id": self.repo, "commit_id": update["head"]})
        payload = {"content": message, "ctime": 20}
        for actual in (payload, None, {**payload, "ctime": 22}, {**payload, "content": "other"}):
            raw = {"ret": actual}
            call = {"request": fixture.POP, "window": [22, 22], "text": fx.first.compact(raw), "typed": raw}
            def record():
                fx.first.record(API, [], "event", call, fixture.event(update, call), ("content", "ctime"))
            if actual is payload:
                record()
                with self.assertRaises(ValueError):
                    fx.first.record(API, [], "drained", call, {"ret": None})
            else:
                with self.assertRaises(ValueError):
                    record()

    def test_incomplete_baseline_never_starts_candidate(self):
        copy = {"cases": [], "phases": dict.fromkeys(fixture.PHASES), "processes": [None] * 4}
        with patch.object(fx.share.data, "prepare", return_value=(None, {})), \
                patch.object(fx.share.data, "storage", return_value={}), \
                patch.object(fx, "prepare", return_value=self.seed), \
                patch.object(fixture, "run_copy", return_value=copy) as run_copy:
            with self.assertRaisesRegex(ValueError, "缺少请求"):
                fixture.run(API, "sqlite", object())
            self.assertEqual(run_copy.call_count, 2)
            self.assertTrue(all(call.args[-1] is None for call in run_copy.call_args_list))
