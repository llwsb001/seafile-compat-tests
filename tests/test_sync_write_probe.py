"""离线核实 v7 写入、短帧、两父提交、统计与交接。原版实测使用隔离运行器。"""

from base64 import b64decode
from copy import deepcopy
import json
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import read_rpc_matrix as rpc
    import sync_write_http as http
    import sync_write_plan as plan
    import sync_write_probe as probe

PROFILES = plan.plan()
STEPS = {key: {s["name"]: s for phase in plan.PHASES for s in spec[phase]} for key, spec in PROFILES.items()}
TRANSFER, CONFLICT = STEPS[plan.TRANSFER], STEPS[plan.CONFLICT]
STAMP = 1_795_625_601


def content(name):
    return b64decode(TRANSFER[name]["http"]["body_base64"], validate=True)


def reply(body=b"", code=b"200 OK"):
    mime = b"Content-Type: text/plain\r\n" if body else b""
    return (b"HTTP/1.1 " + code + b"\r\nContent-Length: " + str(len(body)).encode() + b"\r\n" + mime
            + b"Connection: close\r\n\r\n" + body)


class Inputs(unittest.TestCase):
    def test_frozen_steps_and_checkpoints(self):
        original = plan.cc.frozen("v7/sync-write.json", plan.REQUESTS)["profiles"]
        history = plan.cc.frozen("v7/sync-write.expected.json", plan.HISTORY)
        for key, spec in PROFILES.items():
            self.assertEqual(original[key]["symbols"].items() - spec["symbols"].items(), set())
            counts = [21, 18, 7] if key == plan.TRANSFER else [12, 5, 5]
            self.assertEqual([len(spec[phase]) for phase in plan.PHASES], counts)
            self.assertEqual(len(STEPS[key]), sum(counts))
            for phase in plan.PHASES:
                frozen = [s for s in spec[phase] if "history" in s]
                self.assertEqual([s["history"] for s in frozen], history[key].get(phase, []))
                self.assertEqual([{k: v for k, v in s.items() if k not in ("history", "status", "publish")}
                                  for s in frozen], original[key].get(phase, []))
                batches = list(plan.batches(spec[phase]))
                self.assertEqual([s for batch in batches for s in batch], spec[phase])
                for batch in batches:
                    self.assertTrue(all(s.get("rpc", [None])[0] != plan.ISSUE
                                        and s.get("http", {}).get("method") not in ("POST", "PUT") for s in batch[:-1]))
            self.assertEqual([s["publish"] for s in STEPS[key].values() if "publish" in s], ["left", "merge"])
        self.assertEqual(sum("history" in s for steps in STEPS.values() for s in steps.values()), 47)

    def test_short_second_frame_keeps_first_and_retry_is_byte_identical(self):
        partial, full = content("interrupted-fs-transfer"), content("retry-fs-transfer")
        self.assertEqual(plan.frames(partial, True), plan.frames(full)[:1])
        self.assertEqual(full, content("retry-fs-on-restart"))
        for invalid, interrupted in ((partial, False), (full, True), (full[:43], True),
                                     (full + b"x", False), (b"0" * 40 + full[40:], False)):
            with self.assertRaises(ValueError):
                plan.frames(invalid, interrupted)
        raw = http.request(TRANSFER["interrupted-fs-transfer"]["http"], "/repo/test/recv-fs/")
        head, data = raw.split(b"\r\n\r\n")
        self.assertIn(b"Content-Length: " + str(len(partial)).encode(), head)
        self.assertEqual(data, partial)

    def test_bad_input_linkage_fails_before_start(self):
        for key in ("left_file_id", "right_commit_id", "base", "right_block_id"):
            spec = deepcopy(PROFILES[plan.TRANSFER])
            spec["symbols"][key] = "0" * 40
            with self.subTest(key=key), self.assertRaises(ValueError):
                plan.derive(spec)


class Responses(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        env = patch.dict(os.environ, {"SEAFILE_DATA_DIR": str(self.data)})
        env.start()
        self.addCleanup(env.stop)
        self.s = dict(PROFILES[plan.TRANSFER]["symbols"], token=secrets.token_hex(20))

    def test_rejections_validate_body_header_and_extra_response(self):
        cases = {"reject-publication-without-fs": reply(code=b"446 DERP"),
                 "missing-block-list": reply(b'["left-device.txt"]', b"446 DERP"),
                 "no-token-commit": http.access.DOUBLE}
        for name, wire in cases.items():
            with patch.object(http.access, "fetch", return_value=wire):
                case, _ = http.exchange(TRANSFER[name], self.s, self.s["base"], None)
            self.assertEqual(case["responses"], 2 if name.startswith("no-token") else 1)
            self.assertTrue(case.get("historical_match", True))
            for bad in (wire + b"x", wire[:-1], wire.replace(b"Connection:", b"connection:")):
                with patch.object(http.access, "fetch", return_value=bad), self.assertRaises(ValueError):
                    http.exchange(TRANSFER[name], self.s, self.s["base"], None)
        wrong = reply(b'["lost-device.txt"]', b"446 DERP")
        with patch.object(http.access, "fetch", return_value=wrong), self.assertRaises(ValueError):
            http.exchange(TRANSFER["missing-block-list"], self.s, self.s["base"], None)

    def install(self, symbols, stamp):
        commit = plan.expected_merge(symbols, stamp)
        root = http.read.stored("fs", symbols["repo"], symbols["merge_root_id"])
        root.parent.mkdir(parents=True, exist_ok=True)
        root.write_bytes(zlib.compress(json.dumps(plan.merged_root(symbols), sort_keys=True).encode()))
        path = http.read.stored("commits", symbols["repo"], commit["commit_id"])
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(json.dumps(commit).encode())
        return commit, path

    def test_normalization_requires_exact_clock_parents_and_conflict_tree(self):
        for key, name in ((plan.CONFLICT, "merged-conflict-parents"), (plan.TRANSFER, "merged-parents-and-root")):
            s = dict(PROFILES[key]["symbols"], token=secrets.token_hex(20))
            step = STEPS[key][name]
            cases, wires = [], set()
            for stamp in (STAMP, STAMP + 1):
                commit, path = self.install(s, stamp)
                s["merge"] = oid = commit["commit_id"]
                with patch.object(http.access, "fetch", return_value=reply(path.read_bytes())):
                    case, record = http.exchange(step, s, oid, [stamp, stamp])
                    stale = dict(step, history={"http": {"status": 200, "headers": {}, "body": None}})
                    self.assertFalse(http.exchange(stale, s, oid, [stamp, stamp])[0]["historical_match"])
                self.assertTrue(case["historical_match"])
                self.assertFalse(s["token"] in rpc.canonical([case, record]))
                self.assertEqual(case["raw"], record["normalized_sha256"])
                cases.append(case)
                wires.add(record["wire_sha256"])
            self.assertEqual(cases[0], cases[1])
            self.assertEqual(len(wires), 2)
            with self.assertRaises(ValueError):
                http.verify_merge(s, oid, [STAMP, STAMP])
            for change in ({"parent_id": s["base"]}, {"second_parent_id": None}, {"conflict": 0},
                           {"repo_id": "other"}, {"commit_id": "0" * 40}, {"description": "other"}):
                path.write_bytes(json.dumps(commit | change).encode())
                with self.assertRaises(ValueError):
                    http.verify_merge(s, oid, [stamp, stamp])
            path.write_bytes(json.dumps(commit).encode())
            http.read.stored("fs", s["repo"], s["merge_root_id"]).write_bytes(zlib.compress(b"{}"))
            with self.assertRaises(ValueError):
                http.verify_merge(s, oid, [stamp, stamp])

    def test_first_upload_duplicate_download_and_failed_publication(self):
        s = self.s
        case = {"method": "PUT", "route": "block", "status": 200, "block": s["left_block_id"]}
        for name, method, expected in (("left-put-block", "PUT", "sync-file-upload"),
                                       ("merged-left-block", "GET", "sync-file-download")):
            events = probe.event_plan(TRANSFER[name], dict(case, method=method), s, s["base"])
            self.assertEqual(events, {"stats": {"msg_type": expected, "user_name": s["owner"],
                                                "repo_id": s["repo"], "bytes": 30}})
        self.assertFalse(probe.event_plan(TRANSFER["duplicate-left-block"], case, s, s["base"]))
        self.assertFalse(probe.event_plan(TRANSFER["empty-block-transfer"], dict(case, status=400), s, s["base"]))
        with (patch.object(http, "exchange", return_value=({}, {})),
              patch.object(probe.form, "branch", return_value=(s["left_commit_id"], None)),
              self.assertRaises(ValueError)):
            probe.observe_http(None, TRANSFER["missing-block-list"], s, {"head": s["base"], "merge_window": None})

    def test_replay_checks_queue_identity_branch_and_dynamic_head_before_masking(self):
        s = dict(PROFILES[plan.CONFLICT]["symbols"])
        commit, path = self.install(s, STAMP)
        oid, client = commit["commit_id"], SimpleNamespace(calls=0)
        token, mask = secrets.token_hex(20), secrets.token_hex(40)
        relay = {"mask": mask, "encoded": http.access.mask(token.encode(), mask).hex(), "sha256": rpc.sha(token)}
        steps = [CONFLICT[k] for k in ("right-publish", "merged-head", "merged-conflict-parents", "merged-files")]
        payload = {"symbols": s, "previous": {"token": relay}, "steps": steps, "head": s["left_commit_id"],
                   "merge_window": None}
        stamp = [STAMP, STAMP * 10**9]
        head = reply(json.dumps({"is_corrupted": 0, "head_commit_id": oid}).encode())

        def run(event_head):
            branches = iter([s["left_commit_id"], oid, oid, oid])
            event = {"msg_type": "repo-update", "repo_id": s["repo"], "commit_id": event_head}
            queue = iter([{"ctime": STAMP, "content": json.dumps(event)}, None, None, None])

            def call(_client, request):
                client.calls += 1
                if request[0] == "seafile_branch_gets":
                    value = [{"name": "master", "repo-id": s["repo"], "commit-id": next(branches)}]
                elif request[0] == probe.form.LIST:
                    value = steps[-1]["history"]["rpc"]["ret"]
                else:
                    value = next(queue) if request[1] == "seaf_server.event" else None
                raw = {"ret": value}
                return json.dumps(raw), raw, rpc.expected_decoded(request[0], raw)

            result = {}
            with (patch.object(http, "clocks", return_value=stamp),
                  patch.object(probe.form, "clocks", return_value=stamp),
                  patch.object(probe, "call", call), patch.object(probe.form, "call", call),
                  patch.object(http.access, "fetch", side_effect=[reply(), head, reply(path.read_bytes())])):
                probe.replay(client, payload, result)
            return result

        report = run(oid)
        self.assertEqual(report["head"], oid)
        self.assertEqual(report["http"]["right-publish"]["merge"], commit)
        self.assertTrue(all(case["historical_match"] for case in report["cases"]))
        self.assertNotIn(oid, rpc.canonical(report["cases"]))
        self.assertFalse(token in rpc.canonical(report))
        self.assertEqual(len(probe.inventory(self.data, s["repo"])), 2)
        with self.assertRaises(ValueError):
            run(s["right_commit_id"])


if __name__ == "__main__":
    unittest.main()
