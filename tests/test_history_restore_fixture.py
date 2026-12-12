"""历史恢复夹具的独立请求、对象、反例和原版自比门槛。"""

from copy import deepcopy
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import history_restore_fixture as fx
    import history_restore_probe as probe
    import read_rpc_matrix as rpc

paths, v1 = fx.paths, fx.v1
API = SimpleNamespace(REVISION=fx.share.REVISION, canonical=rpc.canonical,
                      digest=lambda x: rpc.sha(rpc.canonical(x)))
RID = "00000000-0000-4000-8000-000000000001"
START = 1700000000


def file_path(kind, oid):
    return f"{kind}/{RID}/{oid[:2]}/{oid[2:]}"


def append(h, step, stamp):
    _, timed = h.plan_tree(step)
    added = []
    if step.method == paths.PARENTS:
        name = step.leaf.split("/")[0]
        item = {"id": v1.ZERO, "mode": 0o40000, "name": name, "mtime": stamp}
        data = v1.fs_bytes({"dirents": paths.ordered({**h.tree[()], name: item}), "version": 1, "type": 3})
        added.append(file_path("fs", v1.sha1(data)))
    h.append_path(step, [stamp, stamp], stamp, [stamp] * len(timed), added)


def history():
    seed = v1.History(RID)
    for t in range(START, START + 3):
        seed.append([t, t], t, t, t)
    h = fx.History(seed)
    for i, step in enumerate(fx.seed_steps()):
        if step.name == "remove-old":
            h.remember("old")
        if step.name == "seed-/after-base.txt":
            h.remember("base")
        append(h, step, START + i + 3)
    h.remember("updated")
    return h


def restores(key):
    return [step for step in fx.profile_steps(fx.frozen(), key) if isinstance(step, fx.Restore)]


class HistoryTests(unittest.TestCase):
    def test_whole_current_and_old_root_keep_the_previous_head_as_parent(self):
        h = history()
        before = h.head
        old_root = h.commits[-1]["root_id"]
        append(h, fx.Restore("same", fx.REPO, "current", user=fx.READER, output="/"), START + 100)
        self.assertEqual(h.commits[-1]["parent_id"], before)
        self.assertEqual(h.commits[-1]["root_id"], old_root)
        self.assertNotEqual(h.head, before)
        current = h.head
        step = restores("owner-rollback")[-1]
        append(h, step, START + 101)
        base = h.versions["base"][0]
        self.assertEqual(h.commits[-1]["parent_id"], current)
        self.assertEqual(h.commits[-1]["root_id"], base["root_id"])
        self.assertEqual(h.commits[-1]["description"], "Reverted repo to status at 2023-11-14 22:13:49.")
        self.assertNotIn("after-base.txt", h.tree[()])
        self.assertIn("after-base.txt", h.versions["updated"][1][()])

    def test_overwrites_suffixes_nested_empty_directory_and_legacy_modifier(self):
        h = history()
        old = h.versions["old"][1]
        before = deepcopy(h.tree[("work",)])
        for i, step in enumerate(restores("ordinary")):
            if step.publishes:
                append(h, step, START + 100 + i)
        work = h.tree[("work",)]
        for old_name, new_name in (("existing.txt", "existing.txt"), ("notes.txt", "notes (2).txt"),
                                   ("README", "README (1)(null)"), ("archive", "archive (1)")):
            self.assertEqual(work[new_name], {**old[("work",)][old_name], "name": new_name})
        self.assertEqual(work["existing.txt"]["modifier"], paths.WRITER)
        for name in ("archive", "notes.txt", "notes (1).txt", "README"):
            self.assertEqual(before[name], work[name])
        self.assertEqual(h.tree[("work", "archive (1)")], old[("work", "archive")])
        self.assertEqual(h.tree[("work", "archive (1)", "empty")], {})
        self.assertEqual(work["zero.bin"]["id"], v1.ZERO)

    def test_recreated_parent_event_commit_and_clock_crossing(self):
        h = history()
        step, = restores("recreate_parents")
        self.assertTrue(step.parents)
        mkdir = paths.Step("make", paths.PARENTS, "/", "missing/nest", "/missing/nest")
        previous = h.head
        append(h, mkdir, START + 100)
        parent = h.head
        append(h, step, START + 101)
        self.assertEqual([c["parent_id"] for c in h.commits[-2:]], [previous, parent])
        self.assertEqual(h.commits[-2]["description"], 'Added directory "missing/nest"')
        self.assertEqual(h.tree[("missing", "nest")], h.versions["old"][1][("missing", "nest")])
        self.assertEqual(h.tree[()]["missing"]["mtime"], START + 101)
        self.assertEqual(fx.stamp_text(START), "2023-11-14 22:13:20")
        for stamps in ([101, 100], [98, 99], [99.0, 99], [99], [99, 102]):
            with self.assertRaises(ValueError):
                h.append_path(step, [99, 101], 101, stamps, [])

    def test_empty_file_obstruction_keeps_mkdir_commit_despite_failure(self):
        h = history()
        append(h, fx.changes.Change("delete", fx.changes.DELETE, ("/", '["blocked"]'),
                                    'Deleted "blocked"', ("/blocked",)), START + 101)
        append(h, paths.Step("new", paths.EMPTY, "/", "blocked", "/blocked"), START + 102)
        step = fx.partial_restore()
        self.assertEqual(step.expected(), {"ret": -1, "err_code": 500, "err_msg": "internal error"})
        self.assertTrue(step.publishes)
        self.assertFalse(step.scheduled)
        parent, size = h.head, h.size
        stamp = START + 104
        entry = {"id": v1.ZERO, "mode": 0o40000, "mtime": stamp - 1, "name": "nest"}
        data = v1.fs_bytes({"dirents": [entry], "type": 3, "version": 1})
        key = file_path("fs", v1.sha1(data))
        _, timed = h.plan_tree(step)
        self.assertEqual(timed, [("blocked",)])
        with self.assertRaisesRegex(ValueError, "异常目录"):
            deepcopy(h).append_path(step, [stamp - 1, stamp], stamp, [stamp], [])
        h.append_path(step, [stamp - 1, stamp], stamp, [stamp], [key])
        self.assertEqual(h.objects[key], data)
        self.assertEqual(h.commits[-1]["parent_id"], parent)
        self.assertEqual(h.commits[-1]["description"], 'Added directory "blocked/nest"')
        self.assertEqual(h.size, size)
        self.assertEqual(h.tree[()]["blocked"], {
            "id": v1.sha1(data), "mtime": stamp, "name": "blocked", "mode": 0o100644,
            "modifier": v1.OWNER, "size": 0,
        })

    def test_parent_tampering_without_changing_hash_is_detected(self):
        h = history()
        append(h, restores("owner-rollback")[-1], START + 100)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "seafile-data/storage"
            for key, data in h.objects.items():
                path = storage / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(zlib.compress(data) if key.startswith("fs/") else data)
            other = storage / "commits/default/a/b"
            other.parent.mkdir(parents=True)
            other.write_bytes(b"template")
            template = h.verify(root)
            bad = json.dumps({**h.commits[-1], "parent_id": v1.ZERO}, ensure_ascii=False).encode()
            self.assertEqual(v1.commit_id(bad), h.head)
            (storage / file_path("commits", h.head)).write_bytes(bad)
            with self.assertRaisesRegex(ValueError, "父链"):
                h.verify(root, template)


class ProtocolTests(unittest.TestCase):
    def test_v8_wrong_types_and_raw_minus_one(self):
        entries = restores("ordinary")
        self.assertEqual([e.expected() for e in entries[:3]], [{"ret": 0}, {"ret": -1}, {"ret": -1}])
        self.assertEqual(entries[3].expected(), {"ret": -1, "err_code": 503, "err_msg": "Invalid commit"})
        self.assertEqual([e.user for e in restores("readonly") + restores("no_grant")], [v1.OWNER, fx.OUTSIDER])
        self.assertTrue(all(e.publishes for e in restores("readonly") + restores("no_grant")))
        self.assertEqual([s.name for s in fx.boundaries() if s.path == ""], ["file-empty", "dir-empty"])

    def test_wrong_raw_typed_or_request_is_rejected(self):
        h = history()
        step = restores("ordinary")[3]
        request, expected = step.request(h), step.expected()
        call = {"text": fx.first.compact(expected), "typed": {"error": "Invalid commit"},
                "request": API.digest(request)}
        cases = []
        fx.record_change(API, cases, step.name, request, call, expected)
        self.assertEqual(cases[0]["error"], 503)
        for wrong in ({"text": fx.first.compact(dict(reversed(expected.items())))},
                      {"text": '{"ret":-1}'}, {"typed": {"ret": -1}}, {"request": "wrong"}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                fx.record_change(API, [], step.name, request, {**call, **wrong}, expected)

    def test_sqlite_sample_follows_object_checks_without_replaying_request(self):
        ordered = []
        payload = {"requests": [[fx.DIR, RID, "old", "/", v1.OWNER]], "queries": {"q": "SELECT 1"}}
        with patch.object(probe.paths, "run", side_effect=lambda p: ordered.append(p) or {}), \
             patch.object(probe.time, "sleep", side_effect=ordered.append), \
             patch.object(probe.paths.rpc, "sqlite_rows", side_effect=ordered.append):
            probe.run(payload)
        self.assertEqual(ordered, [{**payload, "queries": {}}, 0.01, payload["queries"]])

    def test_initial_sqlite_seed_also_defers_only_the_post_file_sample(self):
        class FakeServer:
            container_id = "id"

            def run(self, script, payload, timeout):
                return script.name, payload, timeout

        api = SimpleNamespace(CServer=FakeServer, docker=Mock())
        server = fx.seed_api(api).CServer()
        self.assertIs(api.CServer, FakeServer)
        first = Path("first_file_probe.py")
        post = {"input": "00", "requests": [[fx.first.POST]], "queries": {"rows": "SELECT 1"}}
        self.assertEqual(server.run(first, post), ("history_restore_probe.py", post, 90))
        self.assertEqual(api.docker.call_count, 3)
        for payload in ({"input": None, "queries": post["queries"]}, {**post, "queries": {}}):
            self.assertEqual(server.run(first, payload), (first.name, payload, 90))
        self.assertEqual(api.docker.call_count, 3)

    def test_no_candidate_after_baseline_diverges(self):
        seed = SimpleNamespace(info={"process": {"container": "seed"}})
        copies = [{"input_sha256": "same", "processes": [{"container": str(i)}],
                   "cases": [{"name": "restore", "raw": str(i)}]} for i in range(2)]
        factory = Mock()
        with patch.object(fx, "prepare", return_value=seed), patch.object(fx, "run_copy", side_effect=copies) as run:
            with self.assertRaisesRegex(ValueError, "raw"):
                fx.run(API, "sqlite", factory)
        self.assertEqual(run.call_count, 2)
        self.assertTrue(all(call.args[3] is None for call in run.call_args_list))
        factory.assert_not_called()
