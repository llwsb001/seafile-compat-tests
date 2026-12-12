"""虚拟库冻结协议、对象、数据库残留、负对照与进程交接。"""

from collections import Counter
from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import read_rpc_matrix as rpc, virtual_create_fixture as fixture
else:
    import read_rpc_matrix as rpc
    import virtual_create_fixture as fixture

API = SimpleNamespace(REVISION=fixture.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())
ORIGIN = "00000000-0000-4000-8000-000000000001"
VIEW = "00000000-0000-4000-8000-000000000002"
ROOT = "a" * 40
STAMP = 1700000000
HEAD = "c59472bf88e667e2e908069ccd171a2424ffa318"
CONTENT = "fed69c77c15ca1cd976448a6898e4052b706a896e91907cdc0f8fd480ca5a9c1"


def seed():
    symbols = {"origin": ORIGIN, "origin_head": "c" * 40, "parent": "d" * 40,
               "owner": fixture.v1.OWNER, "other_owner": "other@example.test"}
    info = {"roots": {"virtual": ROOT, "rejected": fixture.v1.ZERO}, "process": {"container": "setup"},
            "head": symbols["origin_head"], "parent": symbols["parent"], "storage": {}}
    return SimpleNamespace(info=info, symbols=symbols, rows={table: [] for table in fixture.first.TABLES},
                           counters={}, files={}, other="schema", snapshot=None)


def published():
    state = fixture.State(seed())
    state.symbols["virtual"] = VIEW
    item = fixture.plan()["steps"][0]
    call = {"window": [STAMP - 1, STAMP], "rows": {
        "RepoInfo": [[1, VIEW, "v6 team", STAMP]], "Branch": [[1, VIEW, "master", HEAD]]}}
    state.apply(item, fixture.cc.substitute(item["request"], state.symbols), call)
    return state


class ProtocolTest(unittest.TestCase):
    def test_v6_requests_owners_same_name_and_failure_coverage(self):
        p = fixture.plan()
        self.assertEqual([len(p[phase]) for phase in ("c_setup", *fixture.PHASES)], [5, 42, 9, 11, 9])
        self.assertEqual(p["steps"][0]["request"], [fixture.CREATE, "$origin", "team/", "v6 team",
                                                    "compatibility fixture", "$other_owner", ""])
        self.assertEqual(p["steps"][11]["request"][2:4], ["/archive", "v6 team"])
        self.assertEqual(p["after_restart"][0]["python"]["ret"][0]["obj_id"], fixture.v1.ZERO)
        self.assertEqual(p["after_c_handoff"][0]["python"], {"ret": []})
        self.assertEqual(sum(i["frozen"] for phase in fixture.PHASES for i in p[phase]), 9)
        writes = Counter(i["request"][0] for phase in fixture.PHASES[:2] for i in p[phase])
        self.assertEqual((writes[fixture.CREATE], writes[fixture.BASE]), (21, 12))
        for phase in fixture.PHASES:
            self.assertEqual(p[phase][-1]["request"], ["pop_event", "seaf_server.event"])
            self.assertEqual([i["raw"]["ret"] for i in p[phase] if i["request"][0] == "check_permission"],
                             ["rw", None])
        for attr in ("REQUESTS", "EXPECTED"):
            with patch.object(fixture, attr, "bad"), self.assertRaisesRegex(ValueError, "摘要"):
                fixture.plan()

    def test_original_response_bytes_decode_and_sql_checked_separately(self):
        item = fixture.plan()["steps"][6]
        observed = {"text": '{"ret":null,"err_code":503,"err_msg":"Bad path"}',
                    "typed": {"error": "Bad path"}, "inspect": {"published": API.digest([["/team"], ["/team/nested"]])}}
        symbols = {**seed().symbols, "virtual": VIEW}
        case = fixture.record(API, "steps", item, symbols, observed)
        self.assertEqual(case["request"], API.digest(item["request"]))
        self.assertEqual(case["error"], 503)
        for change in ({"typed": {"ret": None}}, {"text": observed["text"] + " "}, {"inspect": {}}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                fixture.record(API, "steps", item, symbols, {**observed, **change})

    def test_sqlite_creation_checks_client_request_and_polls_after_one_call(self):
        symbols, item = seed().symbols, fixture.plan()["steps"][0]
        request = fixture.cc.substitute(item["request"], symbols)
        call = {"text": fixture.first.compact({"ret": VIEW}), "request": API.digest(request)}
        server = Mock(evidence=dict.fromkeys(("pid", "binary", "sha256", "config")))
        server.run.return_value = [call]
        with patch.object(fixture.fx, "poll", return_value="rows") as poll:
            actual, result = fixture.probe(API, server, None, item, symbols)
            self.assertEqual((actual, result["rows"], symbols["virtual"]), (request, "rows", VIEW))
            server.run.assert_called_once()
            self.assertEqual(server.run.call_args.args[1]["queries"], {})
            poll.assert_called_once_with(server, None)
            call["request"] = "different"
            with self.assertRaisesRegex(ValueError, "实际请求"):
                fixture.probe(API, server, None, item, symbols)
        for rid in ("bad", VIEW.replace("4000", "1000"), VIEW[:-1] + "A", None):
            with self.assertRaises(ValueError):
                fixture.check_id(rid)


class PublicationTest(unittest.TestCase):
    def test_new_view_has_origin_root_private_commit_and_original_owner(self):
        state = published()
        self.assertEqual(state.files, {f"commits/{VIEW}/{HEAD[:2]}/{HEAD[2:]}": CONTENT})
        self.assertEqual(state.rows["VirtualRepo"], [[1, VIEW, ORIGIN, "/team", "c" * 40]])
        self.assertEqual(state.rows["RepoOwner"], [[1, VIEW, fixture.v1.OWNER]])
        self.assertEqual(state.rows["RepoSize"], [[1, VIEW, 0, HEAD]])
        self.assertEqual(state.rows["RepoFileCount"], [[1, VIEW, 0]])
        self.assertEqual(state.rows["Branch"], [[1, VIEW, "master", HEAD]])
        item = fixture.plan()["steps"][0]
        for root, stamp, rid in ((fixture.v1.ZERO, STAMP, VIEW), (ROOT, STAMP + 1, VIEW), (ROOT, STAMP, ORIGIN)):
            with self.subTest(root=root, stamp=stamp, repo=rid), self.assertRaises(ValueError):
                bad = fixture.State(seed())
                bad.rows["Repo"] = [[1, ORIGIN]]
                bad.symbols["virtual"] = rid
                bad.roots["virtual"] = root
                bad.apply(item, item["request"], {"window": [STAMP, STAMP], "rows": {
                    "RepoInfo": [[1, rid, "", stamp]], "Branch": [[1, rid, "master", HEAD]]}})

    def test_partial_creation_and_retry_keep_mapping_without_owner_or_stats(self):
        state = fixture.State(seed())
        items = {item["name"]: item for item in fixture.plan()["steps"]}
        reject, retry = items["reject-summary"], items["reuse-partial"]
        commit = fixture.initial_commit(VIEW, fixture.v1.ZERO, "reject", "reject desc", STAMP)
        call = {"window": [STAMP - 1, STAMP + 1], "rows": {
            "Branch": [[1, VIEW, "master", commit["commit_id"]]],
            "VirtualRepo": [[1, VIEW, ORIGIN, "/rejected", state.symbols["origin_head"]]]}}
        state.apply(reject, reject["request"], call)
        self.assertEqual({table for table, rows in state.rows.items() if rows},
                         {"Repo", "RepoHead", "Branch", "VirtualRepo"})
        self.assertEqual(state.symbols["rejected"], VIEW)
        self.assertEqual(state.views["rejected"]["ctime"], STAMP)
        before = deepcopy(state.rows)
        state.apply(retry, retry["request"], {})
        self.assertEqual(state.rows, before)
        call["window"] = [STAMP + 1, STAMP + 2]
        with self.assertRaises(ValueError):
            fixture.State(seed()).apply(reject, reject["request"], call)

    def test_baseline_changes_only_one_column_and_preserves_denied_write(self):
        state = published()
        for item in fixture.plan()["steps"]:
            if item["request"][0] != fixture.BASE:
                continue
            expected = deepcopy(state.rows)
            request = fixture.cc.substitute(item["request"], state.symbols)
            if item["name"] in ("missing-object-accepted", "move-base-to-parent", "same-base"):
                expected["VirtualRepo"][0][4] = request[2]
            state.apply(item, request, {})
            self.assertEqual(state.rows, expected, item["name"])
        self.assertEqual(state.views["virtual"]["base"], "d" * 40)

    def test_real_sqlite_triggers_are_targeted_and_removable(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / fixture.cc.PATHS["seafile.db"]
            path.parent.mkdir()
            with closing(sqlite3.connect(path, isolation_level=None)) as db:
                db.executescript("CREATE TABLE RepoInfo(name); CREATE TABLE VirtualRepo(base_commit);"
                                 "INSERT INTO VirtualRepo VALUES ('old');")
                fixture.faults(root, None)
                db.execute("INSERT INTO RepoInfo VALUES ('ordinary')")
                db.execute("UPDATE VirtualRepo SET base_commit='allowed'")
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("INSERT INTO RepoInfo VALUES ('reject')")
                with self.assertRaises(sqlite3.IntegrityError):
                    db.execute("UPDATE VirtualRepo SET base_commit=?", (fixture.REJECTED,))
                self.assertEqual(db.execute("SELECT base_commit FROM VirtualRepo").fetchone(), ("allowed",))
                fixture.faults(root, None, remove=True)
                db.execute("INSERT INTO RepoInfo VALUES ('reject')")
                db.execute("UPDATE VirtualRepo SET base_commit=?", (fixture.REJECTED,))

    def test_recomputed_id_alone_cannot_hide_wrong_parent_or_extra_storage(self):
        state = published()
        with TemporaryDirectory() as tmp, patch.object(fixture.sql, "stopped", return_value=(state.rows, "", {})), \
                patch.object(fixture.share.data, "storage"):
            root = Path(tmp)
            path = root / "seafile-data/storage" / next(iter(state.files))
            path.parent.mkdir(parents=True)
            commit = fixture.initial_commit(VIEW, ROOT, "v6 team", "compatibility fixture", STAMP)
            path.write_bytes(json.dumps(commit).encode())
            state.export(API, root, None, "", [])
            path.write_bytes(json.dumps({**commit, "parent_id": "1" * 40}).encode())
            self.assertEqual(fixture.v1.commit_id(path.read_bytes()), HEAD)
            with self.assertRaisesRegex(ValueError, "提交原文"):
                state.export(API, root, None, "", [])
            path.write_bytes(json.dumps(commit).encode())
            (path.parent / "extra").write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "存储归属"):
                state.export(API, root, None, "", [])


def report(index, profile):
    phases = {}
    for phase in fixture.PHASES:
        handoff = phase in fixture.PHASES[2:]
        views = {name: {"repo": f"{index}-{name}", "base": "c" * 40} for name in fixture.PATHS}
        if not handoff:
            del views["item"]
            views["virtual"]["base"] = "d" * 40
        phases[phase] = {"views": views, "rows_sha256": "rows", "counters_sha256": "keys", "storage": "files"}
    return {"input_sha256": "input", "mysql_uuid": f"db-{index}", "phases": phases,
            "processes": [{"container": f"{index}-{p}"} for p in fixture.PHASES],
            "cases": [{"phase": phase, "name": item["name"], "method": item["request"][0]}
                      for phase in fixture.PHASES for item in profile[phase]]}


class HandoffTest(unittest.TestCase):
    def test_missing_step_duplicate_instance_and_changed_restart_are_detected(self):
        p = fixture.plan()
        copies = [report(i, p) for i in range(2)]
        fixture.compare(API, "mysql", seed(), p, copies)
        for field in ("processes", "input_sha256", "mysql_uuid", "phases"):
            pair = deepcopy(copies)
            pair[1][field] = "wrong" if field == "input_sha256" else pair[0][field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                fixture.compare(API, "mysql", seed(), p, pair)
        pair = deepcopy(copies)
        pair[1]["phases"]["verify"]["storage"] = "other"
        with self.assertRaisesRegex(ValueError, "重启"):
            fixture.compare(API, "mysql", seed(), p, pair)
        for copy in copies:
            copy["cases"].pop()
        with self.assertRaisesRegex(ValueError, "不完整"):
            fixture.compare(API, "mysql", seed(), p, copies)

    def test_failed_original_pair_prevents_candidate_run(self):
        factories, candidate = [], Mock()

        def run_copy(api, seed, profile, programs, factory):
            factories.append(factory)
            return report(len(factories), profile)

        with patch.object(fixture, "prepare", return_value=seed()), patch.object(fixture, "run_copy", run_copy):
            result = fixture.run(API, "sqlite", candidate)
            self.assertTrue(result["candidate_checked"])
            self.assertEqual(factories, [None, None, candidate])
            factories.clear()
            with patch.object(fixture, "compare", side_effect=ValueError("C 自比失败")), \
                    self.assertRaisesRegex(ValueError, "C 自比失败"):
                fixture.run(API, "sqlite", candidate)
            self.assertEqual(factories, [None, None])

    def test_each_process_stops_before_next_uses_its_export(self):
        events, source = [], seed()

        @contextmanager
        def server(role, root):
            prior = (root / "state").read_text()
            events.append((role, prior))
            yield SimpleNamespace(stop_and_export=lambda dest: (dest / "state").write_text(prior + role))
            events.append("stopped")

        api = SimpleNamespace(CServer=lambda root, db: server("C", root), digest=API.digest)
        stopped = (source.rows, source.other, {})
        with TemporaryDirectory() as tmp, patch.object(fixture, "files", return_value={}), \
                patch.object(fixture.share, "database", return_value="db"), patch.object(fixture, "faults"), \
                patch.object(fixture.sql, "stopped", side_effect=[stopped, (source.rows, "triggers", {}), stopped]), \
                patch.object(fixture.State, "export", side_effect=lambda *args: {}), \
                patch.object(fixture.fx, "identify"), patch.object(fixture.fx, "poll", return_value=source.rows):
            source.root = Path(tmp)
            (source.root / "state").write_text("seed")
            fixture.run_copy(api, source, {phase: [] for phase in fixture.PHASES}, {},
                             lambda root, db: server("R", root))
            self.assertEqual((source.root / "state").read_text(), "seed")
        self.assertEqual(events, [("R", "seed"), "stopped", ("R", "seedR"), "stopped",
                                  ("C", "seedRR"), "stopped", ("C", "seedRRC"), "stopped"])


if __name__ == "__main__":
    unittest.main()
