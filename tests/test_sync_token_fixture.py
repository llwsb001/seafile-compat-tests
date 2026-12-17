"""同步令牌的冻结边界、单次调用、动态引用与双库业务行。"""

from contextlib import closing, contextmanager
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import read_rpc_matrix as rpc, sync_token_fixture as fixture, sync_token_probe as probe
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe as cc
else:
    import ccnet_probe as cc
    import read_rpc_matrix as rpc
    import sync_token_fixture as fixture
    import sync_token_probe as probe

API = SimpleNamespace(digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())
USERS, DEVICES = fixture.USERS, fixture.DEVICES


class SyncTokenTest(unittest.TestCase):
    def test_single_exception_requires_candidate_and_keeps_original_strict(self):
        spec = fixture.profiles()[fixture.REVOKE]
        _, before = fixture.seed_state(spec)
        after = {k: v[1:] for k, v in before.items()}
        step, account = spec["steps"][:2]
        success = {"method": fixture.SINGLE, "status": 0, "error": None, "tokens": []}
        with self.assertRaisesRegex(ValueError, "需要候选"):
            fixture.run(SimpleNamespace(REVISION=fixture.REVISION), "sqlite", single_revoke=True)
        with self.assertRaisesRegex(ValueError, "错误码"):
            fixture.check_step("sqlite", step, success, before, after)
        with self.assertRaisesRegex(ValueError, "业务行"):
            fixture.check_step("sqlite", step, success, before, before, single_revoke=True)
        fixture.check_step("sqlite", step, success, before, after, single_revoke=True)
        fixture.check_step("sqlite", account, {**success, "method": fixture.ACCOUNT},
                           after, after, single_revoke=True)

    def test_exception_rejects_stale_cache_or_shared_instances(self):
        for backend in ("sqlite", "mysql"):
            copies = [{"input_sha256": "same", "mysql_uuid": i,
                       "processes": [{"container": (i, j)} for j in range(3)],
                       "cases": fixture.expected_single(backend, i < 2)} for i in range(3)]
            report = {"backend": backend, "single_revoke": {"equivalent": False, "instances": copies}}
            fixture.verify_isolation(backend, copies, 3)
            copies[2]["cases"][0]["http"]["unpaired"] = 200
            with self.assertRaisesRegex(ValueError, "副本 3"):
                fixture.verify_single(API, report)
            copies[2]["processes"] = copies[0]["processes"]
            with self.assertRaisesRegex(ValueError, "进程重复"):
                fixture.verify_single(API, report)

    def test_preserve_both_frozen_profiles_and_all_six_registered_methods(self):
        frozen = fixture.cc.frozen("v5/sync-tokens.json", fixture.V5)["profiles"]
        plans = fixture.profiles()
        self.assertEqual(plans.keys(), frozen.keys())
        original, all_calls = 0, []
        for name, spec in plans.items():
            item = frozen[name]
            self.assertEqual(set(spec), {"seed", *fixture.PHASES})
            self.assertTrue(spec["seed"][:2] == fixture.cc.substitute(item["seed"], item["symbols"]))
            calls = []
            for phase in fixture.PHASES:
                self.assertTrue(spec[phase])
                for i, step in enumerate(item.get(phase, [])):
                    actual = spec[phase][i]
                    self.assertEqual(actual["name"], step["name"])
                    self.assertTrue(actual["request"] == fixture.cc.substitute(step["request"], item["symbols"]))
                    self.assertEqual(actual.get("capture"), step.get("capture"))
                    original += 1
                calls.extend(spec[phase])
            self.assertEqual(len(calls), len({c["name"] for c in calls}))
            self.assertEqual(spec["after_c_handoff"][-1]["capture"], "continued")
            self.assertEqual(spec["verify"][0]["request"][1], spec["after_c_handoff"][-1]["request"][1])
            all_calls.extend(calls)
        self.assertEqual((original, len(all_calls)), (16, 39))
        self.assertEqual({step["request"][0] for step in all_calls}, {
            "seafile_generate_repo_token", "seafile_delete_repo_token", "seafile_list_repo_tokens",
            "seafile_list_repo_tokens_by_email", "seafile_delete_repo_tokens_by_peer_id",
            "delete_repo_tokens_by_email",
        })
        with patch.object(fixture, "V5", "0" * 64), self.assertRaisesRegex(ValueError, "冻结"):
            fixture.profiles()
        with self.assertRaisesRegex(ValueError, "提交"):
            fixture.run(SimpleNamespace(REVISION="other"), "sqlite")
        with self.assertRaisesRegex(ValueError, "后端"):
            fixture.run(SimpleNamespace(REVISION=fixture.REVISION), "unknown")

    def test_format_references_and_raw_spacing(self):
        step = {"request": [probe.ISSUE], "capture": "fresh"}
        aliases = {}
        for value in (None, 40, "A" * 40, "f" * 39, "1" * 41):
            with self.assertRaisesRegex(ValueError, "格式"):
                probe.fingerprint(value)
        value = "a" * 40
        raw = {"ret": value}
        text, labels, digest = probe.normalized(step, aliases, json.dumps(raw), raw, raw.copy())
        self.assertEqual((text, labels, aliases), ('{"ret": "$fresh"}', ["fresh"], {digest: "fresh"}))
        with self.assertRaisesRegex(ValueError, "重复"):
            probe.normalized(step, aliases, json.dumps(raw), raw, raw.copy())
        listing = {"request": [probe.BY_REPO]}
        rows = {"ret": [{"token": value, "peer-id": None}, {"token": "b" * 40, "peer-id": "other"}]}
        with self.assertRaisesRegex(ValueError, "引用"):
            probe.normalized(listing, aliases, json.dumps(rows), rows, deepcopy(rows))
        aliases[probe.fingerprint("b" * 40)] = "seed"
        typed = deepcopy(rows)
        frame, labels, issued = probe.normalized(listing, aliases, json.dumps(rows), rows, typed)
        self.assertEqual(labels, ["fresh", "seed"])
        self.assertIsNone(issued)
        self.assertEqual(frame, '{"ret": [{"token": "$fresh", "peer-id": null}, '
                                '{"token": "$seed", "peer-id": "other"}]}')
        self.assertTrue(all(v["token"].startswith("$") for v in typed["ret"]))
        with self.assertRaisesRegex(ValueError, "次数"):
            probe.normalized(listing, aliases, json.dumps(rows) * 2, rows, deepcopy(rows))
        with self.assertRaisesRegex(ValueError, "解码"):
            probe.normalized(listing, aliases, json.dumps(rows), rows, typed)

    def test_single_client_call_including_null_and_three_argument_delete(self):
        class Client:
            calls, peer = 0, 7

            def __getattr__(self, method):
                def call(*args):
                    self.request = [method, *args]
                    self.calls += 1
                    self.response = json.dumps(reply)
                    if "err_code" in reply:
                        raise RuntimeError(reply["err_msg"])
                    return reply["ret"]
                return call

        steps = {step["name"]: step for step in fixture.profiles()[fixture.PEER]["steps"]}
        modules = {"ccnet_probe": cc, "read_rpc_matrix": rpc,
                   "pysearpc": SimpleNamespace(SearpcError=RuntimeError),
                   "pysearpc.client": SimpleNamespace(SearpcObjEncoder=json.JSONEncoder)}
        for name, reply in (("issue-new-token", {"ret": "e" * 40}),
                            ("null-argument", {"ret": None, "err_code": 503, "err_msg": "null"}),
                            ("owner-cannot-revoke-another-user-token",
                             {"ret": -1, "err_code": 500, "err_msg": "denied"})):
            client = Client()
            payload = {"step": steps[name], "pid": 7, "aliases": {}, "sqlite": False}
            with patch.dict(sys.modules, modules), patch.object(rpc, "client_for", return_value=client):
                result = probe.run(payload)
                self.assertEqual(client.calls, 1)
                self.assertEqual(result["case"]["request"], API.digest(steps[name]["request"]))
                self.assertEqual(result["case"]["error"], reply.get("err_code"))
                if name == "issue-new-token":
                    self.assertTrue(reply["ret"] not in json.dumps(result))
                    self.assertEqual(result["case"]["decoded"], API.digest({"ret": "$fresh"}))
                else:
                    self.assertEqual(result["case"]["decoded"], API.digest({"error": reply["err_msg"]}))
                with self.assertRaisesRegex(ValueError, "进程或调用次数"):
                    probe.run(payload)
                client.calls = 0
                with self.assertRaisesRegex(ValueError, "进程或调用次数"):
                    probe.run({**payload, "pid": 11})

    def test_sqlite_seed_and_protected_state(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture.data.restore_files(root, "granted")
            spec = fixture.profiles()[fixture.REVOKE]
            fixture.cc.seed_rows(root, None, spec)
            aliases, expected = fixture.seed_state(spec)
            before = fixture.stopped_state(API, root, None, aliases)
            self.assertEqual(before[0], expected)
            with self.assertRaisesRegex(ValueError, "未在本副本"):
                fixture.stopped_state(API, root, None, {})
            with closing(sqlite3.connect(root / fixture.data.PATHS["seafile.db"])) as conn:
                conn.execute("DELETE FROM RepoTokenPeerInfo WHERE rowid = 1")
                conn.commit()
                changed = fixture.stopped_state(API, root, None, aliases)
                self.assertNotEqual(changed[0], expected)
                self.assertEqual(changed[1:], before[1:])
                conn.execute("UPDATE RepoOwner SET owner_id='unrelated' WHERE repo_id=?", (fixture.share.ORIGIN,))
                conn.commit()
                self.assertNotEqual(fixture.stopped_state(API, root, None, aliases)[1], before[1])

    def test_mysql_digests_both_token_columns_and_preserves_types(self):
        fingerprint = probe.fingerprint("1" * 40)
        rows = {USERS: [[2, fingerprint, "repo", "email"]], DEVICES: [[5, fingerprint, "p", None, None, 0, "v"]]}
        lines = [f"{table}\t" + json.dumps(row).encode().hex() for table in rows for row in rows[table]]

        def query(sql):
            self.assertEqual(sql.count("SHA2(token,256)"), 2)
            self.assertEqual(sql.count("ORDER BY id"), 2)
            return "\n".join(lines)

        result = fixture.mysql_rows(SimpleNamespace(query=query))
        self.assertEqual(result, rows)
        normalized = fixture.normalized_rows(result, {fingerprint: "linked"})
        self.assertEqual(normalized[DEVICES], [[5, "linked", "p", None, None, 0, "v"]])
        with self.assertRaisesRegex(ValueError, "缺少"):
            fixture.normalized_rows({USERS: []}, {})

    def test_sqlite_failure_and_mysql_success_keep_unpaired_rows(self):
        spec = fixture.profiles()[fixture.REVOKE]
        step = next(s for s in spec["steps"] if s["name"] == "revoke-paired-by-email")
        _, before = fixture.seed_state(spec)
        before[USERS].append([3, "fresh", "repo", step["request"][1]])
        after = {USERS: [before[USERS][0], before[USERS][2]], DEVICES: [before[DEVICES][0]]}
        success = {"method": fixture.ACCOUNT, "status": 0, "error": None, "tokens": []}
        failure = {**success, "status": -1, "error": 504}
        fixture.check_step("sqlite", step, failure, before, before)
        fixture.check_step("mysql", step, success, before, after)
        with self.assertRaisesRegex(ValueError, "错误码"):
            fixture.check_step("mysql", step, failure, before, before)
        with self.assertRaisesRegex(ValueError, "业务行"):
            fixture.check_step("sqlite", step, failure, before, after)
        with self.assertRaisesRegex(ValueError, "业务行"):
            fixture.check_step("mysql", step, success, before, {**after, USERS: after[USERS][:1]})

    def test_restart_and_c_handoff_consume_only_the_previous_export(self):
        spec = fixture.profiles()[fixture.PEER]
        _, rows = fixture.seed_state(spec)
        events = []
        active = []

        @contextmanager
        def enter(role, root, db, *, config_append):
            self.assertFalse(active)
            active.append(role)
            events.append((role, (root / "stage").read_text(), config_append))
            yield SimpleNamespace(stop_and_export=lambda dest: (dest / "stage").write_text(str(len(events))))
            active.pop()

        def execute(api, server, db, steps, aliases, before, *, single_revoke):
            self.assertFalse(single_revoke)
            for s in steps:
                if "capture" in s:
                    aliases["synthetic-" + s["capture"]] = s["capture"]
            return [], before

        api = SimpleNamespace(CServer=lambda *a, **kw: enter("c", *a, **kw), digest=API.digest)

        def candidate(*args, **kwargs):
            return enter("candidate", *args, **kwargs)

        previous = set()
        with TemporaryDirectory() as tmp, patch.object(fixture.cc, "seed_rows"), \
                patch.object(fixture.share, "identify"), patch.object(fixture, "execute", side_effect=execute), \
                patch.object(fixture, "stopped_state", return_value=(rows, "other", "objects")):
            root = Path(tmp)
            (root / "stage").write_text("0")
            fixture.run_profile(api, "sqlite", root, None, spec, candidate, {}, previous)
            self.assertEqual(events, [("candidate", "0", ""), ("candidate", "1", ""),
                                      ("c", "2", ""), ("c", "3", "")])
            with self.assertRaisesRegex(ValueError, "复用"):
                fixture.run_profile(api, "sqlite", root, None, spec, candidate, {}, previous)


if __name__ == "__main__":
    unittest.main()
