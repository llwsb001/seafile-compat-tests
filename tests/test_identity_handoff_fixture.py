"""身份交接的冻结范围、即时业务行、单次调用与隔离边界。"""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import identity_handoff_fixture as fixture, identity_handoff_probe as probe
    from . import read_rpc_matrix as rpc, sync_token_probe as tokens
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe as cc
else:
    import ccnet_probe as cc
    import identity_handoff_fixture as fixture
    import identity_handoff_probe as probe
    import read_rpc_matrix as rpc
    import sync_token_probe as tokens

API = SimpleNamespace(digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())


def response(step):
    request, reply = step["request"], step["expected"]
    return {"method": request[0], "request": API.digest(request), "raw": rpc.sha(json.dumps(reply["raw"])),
            "json": API.digest(reply["raw"]), "decoded": API.digest(reply["python"]),
            "tokens": [step["capture"]] if "capture" in step else []}


class IdentityHandoffTest(unittest.TestCase):
    def test_frozen_plans_keep_every_request_and_verify_without_writing(self):
        plans = fixture.profiles()
        self.assertEqual(tuple(plans), ("baseline", "handoff"))
        for suite, layout in (("baseline", (0, 2, 1, 1, 1)), ("handoff", (4, 9, 3, 5, 4))):
            digest, expected = fixture.V5[suite]
            frozen = fixture.cc.frozen(f"v5/{suite}.json", digest)["profiles"]
            replies = fixture.cc.frozen(f"v5/{suite}.expected.json", expected)
            name, profile = next(iter(frozen.items()))
            plan = plans[suite]
            self.assertEqual(tuple(plan), ("c_setup", *fixture.PHASES))
            self.assertEqual(tuple(map(len, plan.values())), layout)
            for phase in list(plan)[:-1]:
                for step, raw, reply in zip(plan[phase], profile.get(phase, []), replies[name].get(phase, []),
                                            strict=True):
                    self.assertTrue(step == {**fixture.cc.substitute(raw, profile["symbols"]), "expected": reply})
            self.assertFalse(any(s["request"][0] in fixture.WRITES for s in plan["verify"]))
        handoff = plans["handoff"]
        self.assertEqual([s["request"][0] for s in handoff["verify"]],
                         ["validate_emailuser", "get_user_quota", tokens.BY_USER, "check_permission"])
        self.assertEqual(handoff["verify"][-1]["expected"]["raw"], {"ret": None})
        self.assertIn("role", fixture.targets(handoff["verify"][0])[0])
        self.assertIn("owner", fixture.targets(plans["baseline"]["steps"][0])[0])
        with patch.dict(fixture.V5, baseline=("0" * 64, "0" * 64)), self.assertRaisesRegex(ValueError, "冻结"):
            fixture.profiles()
        with self.assertRaisesRegex(ValueError, "提交"):
            fixture.run(SimpleNamespace(REVISION="other"), "sqlite")
        with self.assertRaisesRegex(ValueError, "后端"):
            fixture.run(SimpleNamespace(REVISION=fixture.REVISION), "other")

    def test_original_client_once_and_no_plain_values_in_evidence(self):
        class Client:
            calls, peer = 0, 7

            def __getattr__(self, method):
                def call(*args):
                    self.calls += 1
                    self.request = [method, *args]
                    self.response = json.dumps(raw)
                    return typed["ret"]
                return call

        modules = {"ccnet_probe": cc, "read_rpc_matrix": rpc, "sync_token_probe": tokens,
                   "pysearpc": SimpleNamespace(SearpcError=RuntimeError),
                   "pysearpc.client": SimpleNamespace(SearpcObjEncoder=json.JSONEncoder)}
        plan = fixture.profiles()["handoff"]
        secret = plan["steps"][0]["request"][-1]
        synthetic = "a" * 40
        with TemporaryDirectory() as tmp, patch.dict(sys.modules, modules), \
                patch.dict(os.environ, SEAFILE_CENTRAL_CONF_DIR=tmp):
            (Path(tmp) / "seafile.conf").write_bytes(b"test")
            for step in (plan["steps"][0], plan["c_setup"][-1], plan["steps"][4]):
                reply = json.loads(json.dumps(step["expected"]).replace("$first_token", synthetic))
                raw, typed = reply["raw"], reply["python"]
                client = Client()
                payload = {"step": step, "pid": 7, "sqlite": False, "config_sha256": rpc.sha("test"),
                           "aliases": {tokens.fingerprint(synthetic): "first_token"} if step is plan["steps"][4] else {}}
                with patch.object(rpc, "client_for", return_value=client):
                    report = probe.run(payload)
                    self.assertEqual(client.calls, 1)
                    self.assertTrue(secret not in json.dumps(report) and synthetic not in json.dumps(report))
                    for key in ("raw", "json", "decoded", "request"):
                        self.assertEqual(report["case"][key], response(step)[key])
                    with self.assertRaisesRegex(ValueError, "进程"):
                        probe.run(payload)
                    client.calls = 0
                    with self.assertRaisesRegex(ValueError, "进程"):
                        probe.run({**payload, "pid": 8})
                    with self.assertRaisesRegex(ValueError, "配置"):
                        probe.run({**payload, "config_sha256": "other"})

    def test_immediate_sql_and_frozen_response_are_independent(self):
        plan = fixture.profiles()["handoff"]
        before = {k: "unchanged" for k in (*fixture.TABLES, "private")}
        for step in (plan["c_setup"][0], plan["steps"][5], plan["steps"][6], plan["steps"][7],
                     plan["after_c_handoff"][3]):
            checks, expected = fixture.targets(step)
            key = fixture.WRITES[step["request"][0]]
            after = {**before, key: "changed", "changed": API.digest(expected["changed"])}
            if key == "EmailUser":
                after["private"] = "new"
            result = response(step)
            self.assertEqual(checks.keys(), expected.keys())
            fixture.check_step(API, step, result, before, after, {}, expected)
            with self.assertRaisesRegex(ValueError, "未落库"):
                fixture.check_step(API, step, result, before, {**after, "changed": "wrong"}, {}, expected)
            with self.assertRaisesRegex(ValueError, "其它表"):
                fixture.check_step(API, step, result, before, {**after, "RepoTokenPeerInfo": "extra"}, {}, expected)
            for field in ("json", "decoded", "request"):
                with self.assertRaises(ValueError):
                    fixture.check_step(API, step, {**result, field: "wrong"}, before, after, {}, expected)
        login = plan["steps"][0]
        with self.assertRaisesRegex(ValueError, "其它表"):
            fixture.check_step(API, login, response(login), before, {**before, "private": "changed"}, {}, {})

    def test_issue_must_match_new_database_row_without_altering_previous_row(self):
        plan = fixture.profiles()["handoff"]
        first, second = plan["c_setup"][-1], plan["steps"][-1]
        user, device = tokens.TABLES
        one, two = "first-digest", "second-digest"
        seed = {one: "first_token"}
        rows = {user: [[1, one, *first["request"][1:]]], device: []}
        observed = {key: "unchanged" for key in fixture.queries(False)}
        before = fixture.state(API, observed, rows, seed)
        rows[user].append([2, two, *second["request"][1:]])
        result = {"case": response(second), "issued": two, "rows": rows, "inspect": observed}
        server = SimpleNamespace(evidence={"pid": 1}, container_id="example", run=lambda *_: result)
        api = SimpleNamespace(docker=lambda *_: None, digest=API.digest)

        def execute():
            return fixture.execute(api, server, None, [second], seed.copy(), before, "config")

        cases, _ = execute()
        self.assertNotIn("private", cases[0]["inspect"])
        self.assertNotIn(two, json.dumps(cases))
        for index in (0, 1):
            changed = deepcopy(rows)
            changed[user][index][2] = "different-repo"
            result["rows"] = changed
            with self.assertRaisesRegex(ValueError, "关联"):
                execute()
        result.update(rows=rows, issued=one)
        with self.assertRaisesRegex(ValueError, "重复签发"):
            execute()
        result.update(issued=None)
        with self.assertRaisesRegex(ValueError, "签发次数"):
            execute()


    def test_sqlite_export_protects_other_data_and_account_sequence(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture.data.restore_files(root, "granted")
            original = fixture.stopped_state(API, root, None, {})
            with closing(sqlite3.connect(root / fixture.data.PATHS["usermgr.db"])) as conn:
                conn.execute("INSERT INTO EmailUser(email,is_staff,is_active) VALUES ('new@example.test',0,1)")
                conn.commit()
                changed = fixture.stopped_state(API, root, None, {})
                self.assertEqual(changed[1:], original[1:])
                self.assertNotEqual(changed[0]["EmailUser"], original[0]["EmailUser"])
                conn.execute("UPDATE sqlite_sequence SET seq=seq+1 WHERE name='EmailUser'")
                conn.commit()
                with self.assertRaisesRegex(ValueError, "自增序号"):
                    fixture.stopped_state(API, root, None, {})
                conn.execute("UPDATE sqlite_sequence SET seq=seq-1 WHERE name='EmailUser'")
                conn.commit()
            with closing(sqlite3.connect(root / fixture.data.PATHS["seafile.db"])) as conn:
                conn.execute("UPDATE RepoOwner SET owner_id='unrelated'")
                conn.commit()
                self.assertNotEqual(fixture.stopped_state(API, root, None, {})[1], original[1])
            (root / "seafile-data/storage/changed").write_bytes(b"extra")
            self.assertNotEqual(fixture.stopped_state(API, root, None, {})[2], original[2])

    def test_mysql_restores_before_query_and_checks_role_in_ccnet(self):
        events = []

        def query(sql):
            events.append(sql)
            return "uuid" if sql == "SELECT @@server_uuid" else ""

        api = SimpleNamespace(docker=lambda *_: "image")
        db = SimpleNamespace(container_id="db", restore=events.append, query=query)
        with self.assertRaisesRegex(ValueError, "镜像"):
            fixture.restore(api, db, {"mysql_image": "other"}, b"snapshot")
        self.assertFalse(events)
        self.assertEqual(fixture.restore(api, db, {"mysql_image": "image"}, b"snapshot"),
                         {"mysql_container": "db", "mysql_uuid": "uuid"})
        self.assertEqual(events, [b"snapshot", "SELECT @@server_uuid"])
        login = fixture.profiles()["handoff"]["after_c_handoff"][0]
        checks = {**fixture.queries(True), **fixture.targets(login)[0]}
        self.assertEqual(fixture.mysql_checks(API, db, checks), {key: API.digest([]) for key in checks})
        sql = events[-1]
        self.assertIn("SHA2(passwd,256)", sql)
        self.assertEqual(sql.count(" FROM ccnet_db.UserRole"), 2)
        self.assertNotIn("FROM ccnet_db.UserQuota", sql)
        self.assertNotIn(login["request"][1], sql)

    def test_single_setup_copied_to_two_originals_and_one_candidate_then_returned_to_c(self):
        plan = fixture.profiles()["handoff"]
        events, active = [], []
        config = ("[database]\ntype=sqlite\ncreate_tables=false\n"
                  "[fileserver]\nhost=127.0.0.1\nport=8082\nuse_go_fileserver=false\n")

        @contextmanager
        def launch(role, root, db, *, config_append):
            self.assertFalse(active)
            self.assertIsNone(db)
            self.assertEqual(config_append, "")
            active.append(role)
            events.append((role, (root / "stage").read_text()))
            container = str(len(events))
            evidence = {"container": container, "pid": 7, "sha256": role, "backend": "sqlite",
                        "config": config, "image": "image", "client": fixture.share.CLIENT,
                        "socket": "/tmp/seaf/seafile-data/seafile.sock",
                        "binary": "/opt/c/bin/seaf-server" if role == "c" else "/tmp/seaf/seaf-server",
                        "revision" if role == "c" else "client_revision": fixture.REVISION}
            try:
                yield SimpleNamespace(container_id=container, evidence=evidence,
                                      stop_and_export=lambda dest: (dest / "stage").write_text(container))
            finally:
                active.pop()

        def execute(api, server, db, steps, aliases, before, config_sha):
            for step in steps:
                if "capture" in step:
                    aliases["ephemeral-" + server.container_id] = step["capture"]
            return [{"name": s["name"], **response(s)} for s in steps], before

        def candidate(*args, **kwargs):
            return launch("candidate", *args, **kwargs)

        api = SimpleNamespace(CServer=lambda *a, **kw: launch("c", *a, **kw), digest=API.digest,
                              docker=lambda *args: "image" if args[2] == "{{.Image}}" else "none")
        initial = ({k: API.digest([]) for k in fixture.TABLES}, "other", {"sha256": "storage"})
        with TemporaryDirectory() as tmp, patch.object(fixture, "execute", side_effect=execute), \
                patch.object(fixture.data, "database", return_value="db"), \
                patch.object(fixture, "stopped_state", return_value=initial):
            root = Path(tmp) / "seed"
            root.mkdir()
            (root / "stage").write_text("0")
            report = fixture.run_profile(api, "sqlite", root, None, {}, plan, candidate, {})
            self.assertFalse(active)
            self.assertEqual(events, [
                ("c", "0"), ("c", "1"), ("c", "2"), ("c", "3"), ("c", "4"),
                ("c", "1"), ("c", "6"), ("c", "7"), ("c", "8"),
                ("candidate", "1"), ("candidate", "10"), ("c", "11"), ("c", "12"),
            ])
            self.assertEqual((report["frozen_calls"], report["calls"], report["writes"]), (21, 25, 9))
            self.assertEqual(report["sha256"], API.digest(report["cases"]))
            self.assertEqual([p["phase"] for p in report["instances"][2]["processes"]], list(fixture.PHASES))
            self.assertNotIn("ephemeral-", json.dumps(report))
            # 将候选工厂误指向 C，必须在实际发请求前拒绝。
            with self.assertRaisesRegex(ValueError, "进程"):
                fixture.run_copy(api, "sqlite", root, None, {}, plan, {}, initial, api.CServer, {"c": "c"}, set())


if __name__ == "__main__":
    unittest.main()
