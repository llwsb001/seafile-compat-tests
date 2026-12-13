"""冻结输入、动态值脱敏、重启、时钟与并发回放的单元检查。"""

import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import uuid4

if __package__:
    from . import read_rpc_matrix as rpc, web_access_fixture as fixture
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe):
            from . import web_access_probe as probe
else:
    import read_rpc_matrix as rpc
    import web_access_fixture as fixture
    import web_access_probe as probe


API = SimpleNamespace(digest=lambda value: rpc.sha(rpc.canonical(value)))


class WebAccessTests(unittest.TestCase):
    def test_frozen_v4_plus_ordinary_internal_operations(self):
        selected = fixture.profiles()
        original = fixture.cc.frozen("v4/manifest.json", fixture.V4)
        self.assertEqual({k: v for k, v in selected.items() if k != "internal"},
                         fixture.cc.substitute(original["profiles"], original["symbols"]))
        self.assertEqual([len(selected[name]["steps"]) for name in fixture.OVERRIDES], [40, 3, 2, 36])
        self.assertEqual(len(selected["lifecycle"]["after_restart"]), 4)
        ordinary = selected["internal"]["steps"][:-3]
        ops = [s["request"][3] for s in ordinary if s.get("alias")]
        self.assertEqual(len(set(ops)), 11)
        self.assertFalse(any(op.startswith(("download-dir", "download-multi")) for op in ops))
        self.assertEqual({s["request"][-1] for s in ordinary if s.get("alias")}, {0, 2, -1})

    def test_compare_raw_bytes_after_replacing_only_the_issued_value(self):
        step = fixture.profiles()["lifecycle"]["steps"][0]

        def observe(token, slots, indent=None):
            response = {"ret": token}
            with patch.object(probe, "call", return_value=(json.dumps(response, indent=indent), response, response)):
                case = probe.observe(None, step, slots)
            self.assertNotIn(token, json.dumps(case))
            return case

        first = str(uuid4())
        self.assertEqual(observe(first, {}), observe(str(uuid4()), {}))
        self.assertNotEqual(observe(first, {})["raw"], observe(first, {}, 2)["raw"])
        with self.assertRaisesRegex(ValueError, "唯一性"):
            observe(first, {"other": first})
        with self.assertRaisesRegex(ValueError, "唯一性"):
            observe(first.upper(), {})

    def test_reload_the_actual_old_value_without_reporting_it(self):
        old = str(uuid4())
        step = fixture.profiles()["lifecycle"]["after_restart"][0]
        payload = {"pid": 5, "config": "", "override": "false", "steps": [step], "previous": rpc.sha(old)}
        with TemporaryDirectory() as tmp, patch.object(probe.rpc, "client_for", return_value=None), \
                patch.object(probe, "identity", return_value=fixture.CLIENT_SHA), \
                patch.object(probe, "RESTART", Path(tmp) / "restart"), \
                patch.object(probe, "call", return_value=('{"ret":null}', {"ret": None}, {"ret": None})) as call:
            probe.RESTART.write_text(old)
            result = probe.run(payload)
            self.assertNotIn(old, json.dumps(result))
            self.assertEqual(result["previous_sha256"], payload["previous"])
            self.assertTrue(call.call_args.args[1] == [fixture.QUERY, old])
            probe.RESTART.write_text(str(uuid4()))
            with self.assertRaisesRegex(ValueError, "旧令牌"):
                probe.run(payload)

    def test_trace_and_timing_are_actual_observations(self):
        spec = fixture.profiles()["leading-zero-ttl"]
        steps = spec["steps"]
        cases = [{"name": step["name"], "phase": "steps", "method": step["request"][0],
                  "request": API.digest(step["request"]), "alias": step.get("alias")} for step in steps]
        run = {"cases": cases, "issued": {"short": "digest"},
               "timing": {"before_ns": 5000, "after_ns": 3_200_010_000, "wait_ns": 3_200_000_000}}
        fixture.check_trace(API, spec, run)
        fixture.check_observations("leading-zero-ttl", run)
        cases[2]["request"] = API.digest([fixture.QUERY, "never-issued"])
        with self.assertRaisesRegex(ValueError, "回放请求"):
            fixture.check_trace(API, spec, run)
        run["timing"]["wait_ns"] -= 1
        with self.assertRaisesRegex(ValueError, "窗口"):
            fixture.check_observations("leading-zero-ttl", run)

    def test_concurrent_records_each_connection_and_rejects_a_second_success(self):
        step = fixture.profiles()["internal"]["steps"][-2]
        responses = iter(["null"] * 7 + ["access"])
        clients = []

        def observe(client, step, tokens):
            clients.append(client)
            return {"result": next(responses)}

        with patch.object(probe.rpc, "client_for", side_effect=lambda pid: object()), \
                patch.object(probe, "observe", side_effect=observe):
            cases, concurrent = probe.consume(11, step, {})
        self.assertEqual(len(set(clients)), 8)
        self.assertEqual(len(cases), 8)
        self.assertEqual((concurrent["successes"], concurrent["empty"]), (1, 7))
        cases.append({"name": "after-concurrent", "result": "null"})
        result = {"cases": cases, "concurrent": concurrent, "issued": {"concurrent": "digest"}}
        fixture.check_observations("internal", result)
        cases[-1]["result"] = "access"
        with self.assertRaisesRegex(ValueError, "mysql C2 internal steps after-concurrent"):
            fixture.check_observations("internal", result, "mysql C2 internal")
        cases[-1]["result"] = "null"
        cases[-2]["result"] = "access"
        with self.assertRaisesRegex(ValueError, "并发消费"):
            fixture.check_observations("internal", result)

    def test_concurrent_failure_identifies_the_first_bad_copy_without_leaking_replies(self):
        api = SimpleNamespace(digest=API.digest, REVISION=fixture.share.REVISION)
        spec = {"steps": fixture.profiles()["internal"]["steps"][-2:]}
        labels = [f"consume-{i}" for i in range(1, 9)] + ["after-concurrent"]
        request = api.digest(spec["steps"][0]["request"])

        def copy(index, successes):
            outcomes = ["access"] * successes + ["null"] * (8 - successes)
            cases = [{"name": name, "phase": "steps", "method": fixture.QUERY, "alias": None,
                      "request": request, "result": value, "raw": "sensitive-response"}
                     for name, value in zip(labels, [*outcomes, "null"])]
            return {"cases": cases, "issued": {}, "input_sha256": "same", "processes": [{"container": index}],
                    "concurrent": {"outcomes": outcomes, "connections": 8, "successes": successes,
                                   "empty": 8 - successes}}

        for i, role in enumerate(("C1", "C2", "candidate")):
            copies = [copy(j, 1) for j in range(i)] + [copy(i, 3)]
            with self.subTest(role=role), patch.object(fixture, "profiles", return_value={"internal": spec}), \
                    patch.object(fixture.data, "prepare", return_value=(None, {})), \
                    patch.object(fixture, "run_profile", side_effect=copies) as replay, \
                    self.assertRaises(ValueError) as exc:
                fixture.run(api, "sqlite", candidate=object())
            self.assertEqual(replay.call_count, i + 1)
            self.assertEqual(str(exc.exception), f"sqlite {role} internal steps consume 8 连接并发消费不符，成功 3，空 5")

    def test_probe_never_echoes_concurrent_client_exceptions(self):
        payload = {"pid": 5, "config": "", "override": None, "steps": [{"concurrent": True}]}
        with patch.object(probe.rpc, "client_for", return_value=None), patch.object(probe, "identity"), \
                patch.object(probe, "consume", side_effect=ValueError("sensitive-request")) as consume, \
                self.assertRaises(rpc.MatrixError) as exc:
            probe.run(payload)
        consume.assert_called_once()
        self.assertEqual(str(exc.exception), "consume 并发消费未完成")

    def test_historical_result_cannot_replace_new_c_observations(self):
        name = "env-enabled"
        old = fixture.cc.frozen("v4/expected.json", fixture.HISTORY)[name]
        cases = [{"name": c["name"], "json": API.digest(c["raw"]), "decoded": API.digest(c["python"])}
                 for c in old]
        self.assertEqual(fixture.historical_differences(API, name, cases), [])
        cases[1]["json"] = API.digest({"ret": None})
        self.assertEqual(fixture.historical_differences(API, name, cases), ["query-env-enabled"])
