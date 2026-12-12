"""回收站冻结输入、负对照、隔离和接管。真实双端 C 另按任务文档运行。"""

from collections import Counter
from contextlib import closing
from copy import deepcopy
import hashlib
import json
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

if __package__:
    from . import read_rpc_matrix as rpc, repo_trash_fixture as fixture
else:
    import read_rpc_matrix as rpc
    import repo_trash_fixture as fixture

sql = fixture.sql
API = SimpleNamespace(REVISION=fixture.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())


def result(plan, identifier):
    return {
        "mysql_uuid": identifier, "input_sha256": "seed",
        "processes": [{"container": identifier + phase} for phase in fixture.PHASES],
        "phases": dict.fromkeys(fixture.PHASES),
        "cases": [{"phase": phase, "name": step["name"], "method": step["request"][0],
                   "frozen": step["frozen"], "raw": "same"}
                  for phase in fixture.PHASES for step in plan[phase]],
    }


class ProtocolTest(unittest.TestCase):
    def test_frozen_coverage_and_mysql_differences(self):
        for backend in ("sqlite", "mysql"):
            plans = fixture.profiles(backend)
            self.assertEqual({k: [len(p[phase]) for phase in fixture.PHASES] for k, p in plans.items()}, {
                fixture.LIBRARY: [13, 1, 3, 4], fixture.SCOPE: [6, 1, 3, 1], fixture.ACTIVE: [1, 1, 2, 1],
                fixture.FAULT: [1, 2, 2, 1], fixture.RESTORED: [5, 3, 2, 5], fixture.ORPHAN: [3, 1, 3, 1],
            })
            self.assertEqual(sum(len(p["c_setup"]) for p in plans.values()), 16)
            cases = [step for p in plans.values() for phase in fixture.PHASES for step in p[phase]]
            self.assertEqual((len(cases), sum(s["frozen"] for s in cases)), (66, 41))
            writes = Counter(s["request"][0] for p in plans.values() for phase in fixture.PHASES[:2]
                             for s in p[phase] if s["request"][0] in sql.WRITES)
            self.assertEqual(writes, {sql.PRUNE: 7, sql.DESTROY: 4, sql.RESTORE: 4, sql.POST: 1, sql.ALL: 2, sql.OWNER: 1})
            expected = [[int(backend == "sqlite")]]
            self.assertEqual(plans[fixture.RESTORED]["steps"][1]["rows"]["tokens"], expected)
            trash = plans[fixture.LIBRARY]["steps"][1]["rows"]
            self.assertEqual([trash["peer"], trash["RepoUserToken"]], [expected, expected])
            self.assertEqual(plans[fixture.ACTIVE]["steps"][0]["rows"]["origin-marked"], [[1]])
        for hashes in (("bad", ""), (fixture.SUITES["repo-prune"][0], "bad")):
            with patch.dict(fixture.SUITES, {"repo-prune": hashes}), self.assertRaisesRegex(ValueError, "摘要"):
                fixture.profiles("sqlite")

    def test_raw_zero_decoded_null_and_original_sql(self):
        item = fixture.profiles("sqlite")[fixture.SCOPE]["steps"][3]
        symbols = {s: s for s in ("one", "same-owner", "other-owner", "missing", "owner")}
        observed = {"text": '{"ret":0}', "typed": {"ret": None},
                    "inspect": {k: API.digest(v) for k, v in item["rows"].items()}}
        fixture.response(API, "steps", item, symbols, observed)
        for error in ({"text": '{"ret": 0}'}, {"typed": {"ret": 0}}, {"inspect": {}}):
            with self.subTest(error=error), self.assertRaises(ValueError):
                fixture.response(API, "steps", item, symbols, {**observed, **error})

    def test_listing_must_match_stored_seconds_on_both_decodings(self):
        plan = fixture.profiles("sqlite")[fixture.LIBRARY]
        item = plan["steps"][10]
        symbols = {**plan["symbols"], "origin_head": "a" * 40}
        obj, typed = fixture.cc.substitute([item["raw"], item["python"]], symbols)
        obj["ret"][0]["del-time"] = typed["ret"][0]["del_time"] = 19
        call = {"text": fixture.first.compact(obj), "typed": typed, "inspect": {},
                "rows": {"RepoTrash": [[1, symbols["origin"], "private", symbols["origin_head"], "owner", 69, -1, 19]]}}
        fixture.response(API, "steps", item, symbols, call)
        for field in ("text", "typed", "rows"):
            changed = deepcopy(call)
            if field == "rows":
                changed["rows"]["RepoTrash"][0][-1] += 1
            elif field == "text":
                changed["text"] = changed["text"].replace('":19,', '":20,')
            else:
                changed["typed"]["ret"][0]["del_time"] += 1
            with self.subTest(field=field), self.assertRaises(ValueError):
                fixture.response(API, "steps", item, symbols, changed)

    def test_missing_steps_and_reused_database_or_process(self):
        plan = fixture.profiles("mysql")[fixture.ACTIVE]
        seed = SimpleNamespace(info={"processes": []})
        copies = [result(plan, "one"), result(plan, "two")]
        fixture.compare(API, "mysql", plan, seed, copies)
        for key in ("processes", "mysql_uuid", "input_sha256", "cases"):
            pair = deepcopy(copies)
            if key == "cases":
                for report in pair:
                    report[key].pop()
            else:
                pair[1][key] = "different" if key == "input_sha256" else pair[0][key]
            with self.subTest(key=key), self.assertRaises(ValueError):
                fixture.compare(API, "mysql", plan, seed, pair)

    def test_candidate_waits_for_all_six_c_comparisons(self):
        factories = []

        def broken(api, seed, db, plan, programs, factory):
            factories.append(factory)
            report = result(plan, str(len(factories)))
            if len(factories) == 12:
                report["cases"][0]["raw"] = "wrong"
            return report

        with patch.object(fixture, "prepare", return_value=SimpleNamespace(info={"processes": []})), \
                patch.object(fixture, "run_copy", side_effect=broken), self.assertRaisesRegex(ValueError, "raw"):
            fixture.run(API, "sqlite", candidate=object())
        self.assertEqual(factories, [None] * 12)

class EffectsTest(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        fixture.share.data.restore_files(self.root, "granted")
        self.plans = fixture.profiles("sqlite")
        self.repo = self.plans[fixture.LIBRARY]["symbols"]["origin"]
        self.path = self.root / fixture.share.data.PATHS["seafile.db"]

    def test_delete_token_join_and_view_cleanup(self):
        plan = self.plans[fixture.LIBRARY]
        fixture.seed_rows(self.root, None, plan["seed"], plan["symbols"])
        rows, _, _ = sql.stopped(API, self.root, None)
        repo, view = self.repo, fixture.share.DOCS
        sql.target(rows, "VirtualRepo", view)[2] = repo
        rows["RepoUserToken"].extend([[2, repo, "owner", "unmatched"], [3, view, "owner", "virtual"]])
        rows["RepoTokenPeerInfo"].append([2, "virtual", None, None, None, 0, None])
        rows["RepoSize"].append([5, repo, 69, "head"])
        rows["RepoFileCount"].append([5, repo, 1])
        observed = {"RepoTrash": [[1, repo, "private", "head", "owner", 69, -1, 10]]}
        for backend in ("mysql", "sqlite"):
            keys = {"RepoTrash": 1, "GarbageRepos": 1} if backend == "mysql" else {}
            actual = sql.update(rows, keys, [sql.DESTROY, repo], True, observed, [10, 11], {}, {})
            self.assertEqual(actual["GarbageRepos"], [[1, view]])
            self.assertEqual(actual["RepoFileCount"], rows["RepoFileCount"])
            self.assertEqual(actual["RepoUserToken"], rows["RepoUserToken"][int(bool(keys)):2])
            self.assertEqual(actual["RepoTokenPeerInfo"], rows["RepoTokenPeerInfo"][int(bool(keys)):])
            for name in ("Repo", "RepoOwner", "RepoHead", "Branch", "RepoGroup", "InnerPubRepo", "SharedRepo",
                         "RepoHistoryLimit", "RepoValidSince", "RepoInfo", "RepoSize", "VirtualRepo"):
                self.assertFalse(any(r[1] in (repo, view) for r in actual[name]))
            for invalid in ([11, 12], [8, 9], [True, 11]):
                with self.assertRaisesRegex(ValueError, "窗口"):
                    sql.update(rows, keys, [sql.DESTROY, repo], True, observed, invalid, {}, {})
            self.assertEqual(sql.update(actual, keys, [sql.DESTROY, repo], True, {}, [], {}, {}), actual)

    def test_failure_must_not_modify_rows_and_trigger_is_removed(self):
        plan = self.plans[fixture.FAULT]
        row, trigger = plan["seed"]
        symbols = plan["symbols"]
        fixture.seed_rows(self.root, None, [row], symbols)
        before = sql.stopped(API, self.root, None)
        fixture.fault(self.root, None, trigger)
        rows, schema, _ = sql.stopped(API, self.root, None)
        self.assertNotEqual(schema, before[1])
        self.assertEqual(rows, before[0])
        with closing(sqlite3.connect(self.path)) as connection, self.assertRaises(sqlite3.IntegrityError):
            connection.execute("REPLACE INTO GarbageRepos VALUES (?)", (symbols["missing"],))
        request = [sql.PRUNE, symbols["missing"]]
        self.assertEqual(sql.update(rows, {}, request, False, {}, [], {}, symbols), rows)
        with self.assertRaisesRegex(ValueError, "行或主键"):
            fixture.settled(None, None, rows, rows, {**rows, "RepoTrash": []}, "失败")
        fixture.fault(self.root, None, trigger, remove=True)
        self.assertEqual(sql.stopped(API, self.root, None), before)
        marked = sql.update(rows, {}, request, True, {}, [], {}, symbols)
        self.assertFalse(marked["RepoTrash"])
        self.assertEqual(marked["GarbageRepos"], [[1, symbols["missing"]]])
        retry = sql.update(marked, {}, request, True, {}, [], {}, symbols)
        self.assertEqual(retry["GarbageRepos"], [[2, symbols["missing"]]])

    def test_missing_head_and_active_library_have_different_effects(self):
        plan = self.plans[fixture.ORPHAN]
        symbols = plan["symbols"]
        fixture.seed_rows(self.root, None, plan["seed"], symbols)
        rows, _, _ = sql.stopped(API, self.root, None)
        for request in ([sql.OWNER, symbols["owner"]], [sql.ALL], [sql.RESTORE, symbols["orphan"]]):
            self.assertEqual(sql.update(rows, {}, request, request[0] != sql.RESTORE, {}, [], {}, symbols), rows)
        active = sql.update(rows, {}, [sql.PRUNE, self.repo], True, {}, [], {}, symbols)
        self.assertEqual(active["Repo"], rows["Repo"])
        self.assertEqual(active["Branch"], rows["Branch"])
        self.assertEqual(active["GarbageRepos"], [[1, self.repo]])
        self.assertFalse(any(row[1] == self.repo for row in active["RepoInfo"]))
        self.assertEqual(active["RepoTrash"], rows["RepoTrash"])

    def test_tampered_parent_is_detected_even_if_id_matches(self):
        v1 = fixture.v1
        oid = sql.target(sql.stopped(API, self.root, None)[0], "Branch", self.repo)[3]
        h = v1.History(self.repo)
        h.commits.append(fixture.commit(self.root, self.repo, oid))
        entry = {"id": v1.ZERO, "mode": 0o100644, "modifier": v1.OWNER,
                 "mtime": 19, "name": "next.txt", "size": 0}
        directory = v1.fs_bytes({"dirents": [entry], "type": 3, "version": 1})
        obj = {**h.commits[-1], "parent_id": "f" * 40, "root_id": v1.sha1(directory),
               "description": 'Added "next.txt"', "ctime": 19}
        obj["commit_id"] = v1.commit_id(json.dumps(obj).encode())
        for kind, key, data in (("commits", obj["commit_id"], json.dumps(obj).encode()),
                                ("fs", obj["root_id"], zlib.compress(directory))):
            dest = self.root / "seafile-data/storage" / kind / self.repo / key[:2] / key[2:]
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        with self.assertRaisesRegex(ValueError, "父链"):
            fixture.append_empty(self.root, h, (obj["commit_id"], 19, "next.txt", [18, 19]))


if __name__ == "__main__":
    unittest.main()
