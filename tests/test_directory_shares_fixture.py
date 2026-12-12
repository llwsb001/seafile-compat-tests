"""目录分享负对照，不启动 Docker 且只写临时副本。"""

from collections import Counter
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

if __package__:
    from . import directory_shares_fixture as fixture
else:
    import directory_shares_fixture as fixture

plan, model, rpc = fixture.plan, fixture.model, fixture.rpc
fx, share = fixture.fx, fixture.share
API = SimpleNamespace(REVISION=share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())


class DirectorySharesTest(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        share.data.restore_files(self.root, "granted")
        rows, self.schema, counters = fx.sql.stopped(API, self.root, None)
        self.seed = SimpleNamespace(root=self.root, rows=rows, counters=counters,
                                    roots={(share.ORIGIN, "/team"): fx.v1.ZERO})
        self.state = model.State(API, self.seed, {"origin": share.ORIGIN})
        self.rid = str(uuid4())

    def test_frozen_steps_and_boundary_coverage(self):
        for backend in ("sqlite", "mysql"):
            profile = plan.plan_for(backend)
            phases = [profile[p] for p in ("c_setup", *plan.PHASES)]
            self.assertEqual(list(map(len, phases)), [4, 86, 17, 10, 7])
            self.assertEqual([sum(s["frozen"] for s in phase) for phase in phases], [3, 11, 7, 2, 0])
            first, restart = phases[1:3]
            self.assertEqual(Counter(s["request"][0] for s in first + restart if s["request"][0] in plan.WRITES),
                             Counter(dict(zip(plan.WRITES, (15, 15, 13, 10, 11, 12), strict=True))))
            self.assertEqual({s["request"][0] for s in first if s["name"].startswith("reject-")}, set(plan.WRITES))
        for pair in (("", plan.V6[1]), (plan.V6[0], "")):
            with patch.dict(plan.plan_for.__globals__, V6=pair), self.assertRaisesRegex(ValueError, "摘要"):
                plan.plan_for("sqlite")

    def test_trigger_scope_and_removal(self):
        initial = fx.sql.stopped(API, self.root, None)
        model.faults(self.root, None)

        def execute(sql, params):
            fx.cc.seed_rows(self.root, None, {"seed": [{"sql": sql, "params": params}]})

        for table, fields, denied, held in (
            ("SharedRepo", "from_email,to_email", [share.OWNER, plan.REJECT], [share.OWNER, plan.LOCKED]),
            ("RepoGroup", "group_id,user_name", [900, share.OWNER], [plan.MAX_GROUP, share.OWNER]),
        ):
            insert = f"INSERT INTO {table}(repo_id,{fields},permission) VALUES (?,?,?,'r')"
            with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture"):
                execute(insert, [self.rid, *denied])
            execute(insert, [self.rid, *held])
            for action in (f"UPDATE {table} SET permission='rw'", f"DELETE FROM {table}"):
                with self.assertRaisesRegex(sqlite3.IntegrityError, "fixture"):
                    execute(action + " WHERE repo_id=?", [self.rid])
        model.faults(self.root, None, remove=True)
        for table in ("SharedRepo", "RepoGroup"):
            execute(f"DELETE FROM {table} WHERE repo_id=?", [self.rid])
        self.assertEqual(fx.sql.stopped(API, self.root, None), initial)

    def test_duplicate_and_case_rules(self):
        for mysql in (False, True):
            counters = {"SharedRepo": 7, "RepoGroup": 7} if mysql else {}
            rows = deepcopy(self.seed.rows)

            def change(method, *args, ret=0):
                req = [method, share.ORIGIN, "docs/", *args]
                model.change(rows, counters, req, plan.step("change", req, ret), {"view": share.DOCS})

            owner, reader = share.OWNER.upper(), share.READER.upper()
            change(plan.USER, owner, reader, "rw", "", ret="$view")
            self.assertEqual(rows, self.seed.rows)
            change(plan.SET_USER, owner, reader, "rw")
            self.assertEqual(rows["SharedRepo"][3][4], "rw")
            change(plan.DEL_USER, owner, reader)
            self.assertEqual(len(rows["SharedRepo"]), 5 if mysql else 6)
            change(plan.SET_GROUP, owner, 1, "rw")
            self.assertEqual(fx.target(rows, "RepoGroup", share.DOCS)[4], "rw" if mysql else "r")
            old = deepcopy(rows)
            req = [plan.GROUP, share.ORIGIN, "/docs", share.OWNER, 1, "r", ""]
            model.change(rows, counters, req, plan.reject("duplicate-group", req, "duplicate", 500), {})
            self.assertEqual(rows, old)
            self.assertEqual(counters, {"SharedRepo": 7, "RepoGroup": 8} if mysql else {})

    def publish(self, state, rid, stamp=10):
        observed = {"VirtualRepo": [[5, rid, share.ORIGIN, "/team", "ignored"]],
                    "RepoInfo": [[13, rid, "team", stamp]]}
        state.publish("virtual", [plan.USER, share.ORIGIN, "team/"], {"rows": observed, "window": [10, 11]})
        return state.views["virtual"]

    def test_only_validated_random_fields_are_replaced(self):
        first = self.publish(self.state, self.rid)
        other = model.State(API, self.seed, {"origin": share.ORIGIN})
        second = self.publish(other, str(uuid4()), 11)
        self.assertNotEqual(first["head"], second["head"])
        self.assertEqual(self.state.stable(API), other.stable(API))
        for field, value in (("RepoInfo", "name"), ("RepoOwner", "other"), ("RepoSize", 1)):
            bad = deepcopy(self.state.rows)
            bad[field][-1][2] = value
            with self.assertRaisesRegex(ValueError, field):
                fx.settled(None, None, self.seed.rows, self.state.rows, bad, "tampered")
        for stamp in (9, 12, 10.0, True):
            with self.assertRaisesRegex(ValueError, "时间"):
                self.publish(model.State(API, self.seed, {"origin": share.ORIGIN}), self.rid, stamp)

    def test_unexpected_parent_and_extra_files(self):
        view = self.publish(self.state, self.rid)
        head = view["head"]
        path = self.root / "seafile-data/storage/commits" / self.rid / head[:2] / head[2:]
        path.parent.mkdir(parents=True)
        obj = model.view_commit(self.rid, view["root"], "team", 10)
        path.write_bytes(json.dumps(obj).encode())
        with patch.object(fx.sql, "stopped", return_value=(self.state.rows, self.schema, {})):
            self.state.export(API, self.root, None, self.schema, [])
            bad = json.dumps({**obj, "parent_id": view["base"]}).encode()
            self.assertEqual(fx.v1.commit_id(bad), head)
            path.write_bytes(bad)
            with self.assertRaisesRegex(ValueError, "对象"):
                self.state.export(API, self.root, None, self.schema, [])
            path.write_bytes(json.dumps(obj).encode())
            path.with_name("extra").write_bytes(b"extra")
            with self.assertRaisesRegex(ValueError, "对象"):
                self.state.export(API, self.root, None, self.schema, [])

    def test_sqlite_new_view_samples_only_after_the_rpc(self):
        scripts = []
        profile = plan.plan_for("sqlite")
        for step in (s for phase in plan.PHASES for s in profile[phase]
                     if s.get("capture") and s["request"][0] != plan.USER):
            symbols = {**profile["symbols"], "virtual": share.DOCS, "origin": share.ORIGIN}
            request = fx.cc.substitute(step["request"], symbols)
            scripts.clear()

            def run(script, payload):
                scripts.append(script.name)
                if "batch" in payload:
                    self.assertFalse(payload["queries"])
                    self.assertEqual([s["request"] for s in payload["batch"]], [request])
                    return [{"text": json.dumps({"ret": self.rid}), "request": API.digest(request)}]
                self.assertEqual(payload["requests"], [])
                self.assertEqual(payload["queries"], fx.first.sqlite_queries())
                return {"rows": self.state.rows}

            evidence = dict.fromkeys(("pid", "binary", "sha256", "config"))
            server = SimpleNamespace(run=run, evidence=evidence)
            actual, call = fixture.probe(API, server, None, step, symbols)
            self.assertEqual(actual, request)
            self.assertEqual(symbols[step["capture"]], self.rid)
            self.assertEqual(call["rows"], self.state.rows)
            self.assertEqual(scripts, ["repo_trash_probe.py", "first_file_probe.py"])

    def test_reject_invalid_raw_or_decoding(self):
        item = plan.step("read", [plan.PERM, "$origin", share.READER], "r")
        call = {"text": '{"ret":"r"}', "typed": {"ret": "r"}, "inspect": {}}
        fixture.record(API, "steps", item, call, self.state)
        for bad in ({"text": '{"ret": "r"}'}, {"typed": {"ret": "rw"}}, {"inspect": {"extra": ""}}):
            with self.assertRaises(ValueError):
                fixture.record(API, "steps", item, {**call, **bad}, self.state)


if __name__ == "__main__":
    unittest.main()
