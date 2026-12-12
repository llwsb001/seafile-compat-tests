"""事件原文、解码、时序及多进程交接的正反对照。"""

from collections import defaultdict, deque
from contextlib import contextmanager
from copy import deepcopy
import hashlib
import json
import shutil
import sqlite3
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

if __package__:
    from . import event_queue_fixture as fixture, read_rpc_matrix as rpc
    with patch.dict(sys.modules, read_rpc_matrix=rpc):
        from . import ccnet_probe
        with patch.dict(sys.modules, ccnet_probe=ccnet_probe):
            from . import event_queue_probe as probe
else:
    import event_queue_fixture as fixture
    import event_queue_probe as probe
    import read_rpc_matrix as rpc


def digest(value):
    return rpc.sha(rpc.canonical(value))


def response(step):
    reply = step["expected"]
    raw = digest(reply["raw"])
    return {
        "case": {"request": digest(step["request"]), "method": step["request"][0], "json": raw,
                 "decoded": None if step.get("raw_only") else digest(reply["python"]),
                 "raw": raw, "error": reply["raw"].get("err_code")},
        "window": [102, 102] if "time_fields" in step else [100, 101],
        "ctime": 100 if "time_fields" in step else None, "original_sha256": raw,
    }


class EventsTest(unittest.TestCase):
    def setUp(self):
        self.plan = fixture.plan()
        self.steps = self.plan["steps"]
        self.api = SimpleNamespace(digest=digest)

    def test_frozen_steps_and_pending_at_stop(self):
        self.assertEqual([len(steps) for steps in self.plan.values()], [22, 3, 5, 1])
        self.assertEqual(sum(bool(step.get("raw_only")) for step in self.steps), 5)
        self.assertEqual(sum(step["expected"]["raw"].get("err_code") == 503 for step in self.steps), 8)
        for phase, steps in self.plan.items():
            pending = defaultdict(deque)
            for step in steps:
                fixture.check_step(self.api, step, response(step), pending)
            self.assertEqual(sum(map(len, pending.values())), int(phase in ("steps", "after_c_handoff")))

    def test_reject_wrong_fifo_content_channel_and_pop_time(self):
        step = self.steps[4]
        for label, mutation in (("order", lambda q: q[step["request"][1]].reverse()),
                                ("channel", lambda q: q.clear()),
                                ("message", lambda q: q[step["request"][1]].appendleft(("wrong", 100, 101)))):
            pending = defaultdict(deque)
            for publish in self.steps[1:4]:
                fixture.check_step(self.api, publish, response(publish), pending)
            mutation(pending)
            with self.subTest(label=label), self.assertRaises(ValueError):
                fixture.check_step(self.api, step, response(step), pending)
        for stamp in (99, 102, 100.0, None):
            pending = defaultdict(deque)
            fixture.check_step(self.api, self.steps[1], response(self.steps[1]), pending)
            with self.subTest(stamp=stamp), self.assertRaises(ValueError):
                fixture.check_step(self.api, step, {**response(step), "ctime": stamp}, pending)

    def test_reject_wrong_request_empty_result_error_or_decoding(self):
        for index, key, value in ((1, "request", digest([])), (6, "json", digest({"ret": {}})),
                                  (12, "error", 500), (12, "decoded", digest({"ret": -1})),
                                  (14, "decoded", digest(None)), (17, "json", digest({"ret": None})),
                                  (20, "json", digest({"ret": "queued"}))):
            step = self.steps[index]
            changed = response(step)
            changed["case"][key] = value
            with self.subTest(index=index, key=key), self.assertRaises(ValueError):
                fixture.check_step(self.api, step, changed, defaultdict(deque))

    def test_only_numeric_ctime_changes_in_original_frame(self):
        request = self.steps[4]["request"]
        client = SimpleNamespace(calls=1, request=request)
        text = '{"ret": {"content": "☁ 123", "ctime": 123}}'
        raw = json.loads(text)
        with patch.object(probe.cc, "call", return_value=(text, raw, deepcopy(raw))) as call:
            result = probe.call(client, request, False, True)
            call.assert_called_once_with(client, request)
        self.assertEqual(result["original_sha256"], rpc.sha(text))
        self.assertEqual(result["case"]["raw"], rpc.sha('{"ret": {"content": "☁ 123", "ctime": "<unix-seconds>"}}'))
        self.assertEqual(result["ctime"], 123)
        for invalid in (text.replace("123}}", "123.0}}"), text.replace("123}}", '123, "ctime": 123}}')):
            with patch.object(probe.cc, "call", return_value=(invalid, json.loads(invalid), json.loads(invalid))):
                with self.assertRaises(ValueError):
                    probe.call(client, request, False, True)

    def test_raw_only_single_send_and_no_fake_python_result(self):
        step = self.steps[14]
        client = SimpleNamespace(calls=0)

        def send(request):
            client.calls += 1
            client.request = json.loads(request)
            return rpc.canonical(step["expected"]["raw"])

        client.call_remote_func_sync = send
        result = probe.call(client, step["request"], True, False)
        self.assertIsNone(result["case"]["decoded"])
        self.assertEqual(client.calls, 1)
        with self.assertRaisesRegex(ValueError, "发送次数"):
            probe.call(client, step["request"], True, False)

    def test_reject_wrong_peer_and_live_data(self):
        step = self.steps[0]
        result = {**response(step), "peer": 5, "storage": "storage", "sqlite": "db"}
        server = SimpleNamespace(container_id="id", evidence={"pid": 5}, run=lambda *_: result)
        self.api.docker = lambda *_: None
        for field, change in (("peer", 6), ("storage", "changed"), ("sqlite", None)):
            with self.subTest(field=field), patch.dict(result, {field: change}), self.assertRaises(ValueError):
                fixture.execute(self.api, server, None, [step], "config", "db", {"sha256": "storage"})
        with self.assertRaisesRegex(ValueError, "MySQL"):
            fixture.execute(self.api, server, SimpleNamespace(snapshot=lambda: b"changed"), [step],
                            "config", "db", {"sha256": "storage"})


class HandoffTest(unittest.TestCase):
    def setUp(self):
        self.launches = []
        self.active = False
        self.change = None
        self.api = SimpleNamespace(
            REVISION=fixture.REVISION, digest=digest, CServer=lambda root, db: self.launch("c", root, db),
            file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest(),
            docker=lambda *args: "image" if args[2] == "{{.Image}}" else "none",
        )

    @contextmanager
    def launch(self, role, root, db):
        self.assertFalse(self.active)
        self.assertIsNone(db)
        self.active = True
        self.launches.append((role, (root / "stage").read_text() if (root / "stage").exists() else "seed"))
        container = str(len(self.launches))
        evidence = {
            "container": container, "pid": 5, "backend": "sqlite", "image": "image", "sha256": role,
            "revision" if role == "c" else "client_revision": fixture.REVISION,
            "client": fixture.share.CLIENT, "socket": "/tmp/seaf/seafile-data/seafile.sock",
            "binary": "/opt/c/bin/seaf-server" if role == "c" else "/tmp/seaf/seaf-server",
            "config": ("[database]\ntype=sqlite\ncreate_tables=false\n"
                       "[fileserver]\nhost=127.0.0.1\nport=8082\nuse_go_fileserver=false\n"),
        }

        def export(dest):
            shutil.copytree(root, dest, dirs_exist_ok=True)
            (dest / "stage").write_text(container)
            if self.change == "object":
                (dest / "seafile-data/storage/extra").write_bytes(b"extra")
            if self.change == "database":
                db = sqlite3.connect(dest / fixture.data.PATHS["seafile.db"])
                try:
                    db.execute("UPDATE RepoOwner SET owner_id='changed'")
                    db.commit()
                finally:
                    db.close()

        try:
            yield SimpleNamespace(container_id=container, evidence=evidence, stop_and_export=export)
        finally:
            self.active = False

    def execute(self, api, server, db, steps, *args):
        cases = [{"name": step["name"], **response(step)["case"]} for step in steps]
        if self.change == "omit":
            cases.pop()
        if self.change == "raw" and server.container_id == "5":
            cases[0]["raw"] = digest("different whitespace")
        return cases, []

    def run_replay(self, *, wrong=False):
        candidate = self.api.CServer if wrong else lambda root, db: self.launch("candidate", root, db)
        with patch.object(fixture, "execute", side_effect=self.execute):
            return fixture.run(self.api, "sqlite", candidate)

    def test_two_originals_then_candidate_restart_and_two_c_processes(self):
        report = self.run_replay()
        self.assertEqual(self.launches, [
            ("c", "seed"), ("c", "1"), ("c", "2"), ("c", "3"),
            ("c", "seed"), ("c", "5"), ("c", "6"), ("c", "7"),
            ("candidate", "seed"), ("candidate", "9"), ("c", "10"), ("c", "11"),
        ])
        profile = report["profiles"][fixture.PROFILE]
        self.assertEqual((report["frozen_calls"], report["calls"]), (25, 31))
        self.assertEqual(profile["sha256"], digest(profile["cases"]))
        self.assertEqual(len({copy["input_sha256"] for copy in profile["instances"]}), 1)
        self.assertTrue(report["candidate_checked"])
        self.assertFalse(self.active)

    def test_failed_c_comparison_blocks_candidate(self):
        self.change = "raw"
        with self.assertRaisesRegex(ValueError, "raw"):
            self.run_replay()
        self.assertEqual(len(self.launches), 8)

    def test_wrong_program_missing_steps_or_export_drift(self):
        for change, reason in (("program", "进程"), ("omit", "缺少"), ("object", "存储"), ("database", "数据库")):
            self.change = change
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, reason):
                self.run_replay(wrong=change == "program")
            self.assertFalse(self.active)


if __name__ == "__main__":
    unittest.main()
