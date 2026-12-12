"""多文件原始帧、覆盖解码、失败残留及旧基点双亲的回归与反例。"""

from collections import Counter
import hashlib
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

with patch.object(sys, "path", [str(Path(__file__).resolve().parent), *sys.path]):
    import file_import_fixture as fixture
    import file_import_probe as probe
    import read_rpc_matrix as rpc

paths, v1 = fixture.paths, fixture.v1
RID = "00000000-0000-4000-8000-000000000001"
START = 1700000000
REMOTE = "be2bf1562dd206afcd469c0ed7990855898ebb6a"
STEPS = {s.name: s for phase in paths.PHASES for s in fixture.plan(phase)}
API = SimpleNamespace(canonical=rpc.canonical, digest=lambda value: rpc.sha(rpc.canonical(value)),
                      REVISION=paths.share.REVISION)


def key(kind, oid):
    return f"{kind}/{RID}/{oid[:2]}/{oid[2:]}"


def history(stop, remote=REMOTE):
    seed = v1.History(RID)
    for t in range(START, START + 3):
        seed.append([t, t], t, t, t)
    h = fixture.History(seed)
    for i, step in enumerate(STEPS.values()):
        t = START + 100 + i
        if step.method == paths.DIR:
            h.append_path(step, [t, t], t, [t], [])
        else:
            h.index(step)
            if step.output:
                entries = [{"obj-name": n, "mtime": t} for n in dict.fromkeys(step.output)]
                listings = {(): entries}
                if step.parent != "/":
                    parent = "Café" if step.parent.startswith("Caf") else "docs"
                    listings = {(): [{"obj-name": parent, "mtime": t}], (parent,): entries}
                h.publish(step, [t, t], t, listings, [key("commits", remote)])
        if step.name == stop:
            return h
    raise KeyError(stop)


def response(step, h):
    raw = step.expected()
    typed = {"error": raw["err_msg"]} if step.error else raw
    return {"text": fixture.first.compact(raw), "typed": typed if step.method == fixture.PUT else None,
            "sources": {str(i): hashlib.sha256(d).hexdigest() for i, d in enumerate(step.inputs) if d is not None},
            "request": API.digest(step.request(h)), "added": [], "rows": {}}


class ProtocolTests(unittest.TestCase):
    def test_raw_batch_only_and_real_client_for_put(self):
        client = Mock(spec=["call_remote_func_sync"])
        client.call_remote_func_sync.return_value = '{"ret":"[]"}'
        batch = STEPS["multi-nfc"].request(SimpleNamespace(repo=RID))
        self.assertEqual(batch[3], '["\\u006e\u0301.txt"]')
        self.assertEqual(probe.invoke(client, batch), ('{"ret":"[]"}', None))
        client.call_remote_func_sync.assert_called_once_with(json.dumps(batch))
        with self.assertRaisesRegex(ValueError, "包装"):
            probe.invoke(Mock(), batch)
        request = STEPS["put-current"].request(history("put-empty"))
        with patch.object(probe.rpc.cc, "call", return_value=("raw", {}, "decoded")) as invoke:
            self.assertEqual(probe.invoke(client, request), ("raw", "decoded"))
            invoke.assert_called_once_with(client, request)

    def test_put_decoded_string_and_original_error(self):
        h = history("multi-root")
        for label in ("put-old-merge", "put-empty", "put-missing"):
            step = STEPS[label]
            request = step.request(h)
            call = response(step, h)
            cases = []
            fixture.record(API, cases, step, request, call)
            self.assertEqual(cases[0]["decoded"], API.digest(call["typed"]))
            for field, wrong in (("typed", {"ret": 0}), ("text", '{"ret":0}'), ("request", "other")):
                with self.subTest(label=label, field=field), self.assertRaises(ValueError):
                    fixture.record(API, [], step, request, {**call, field: wrong})
        self.assertEqual(STEPS["put-old-merge"].expected(), {"ret": "c5793ed0669b13776d4bfe5ba053b9015a88bb09"})
        self.assertEqual(STEPS["put-empty"].expected(), {"ret": v1.ZERO})

    def test_batch_inner_json_is_a_string_with_spaces_and_order(self):
        h = history("multi-retry")
        step = STEPS["multi-duplicates"]
        call = response(step, h)
        cases = []
        fixture.record(API, cases, step, step.request(h), call)
        self.assertIsNone(cases[0]["decoded"])
        items = json.loads(step.expected()["ret"])
        self.assertEqual([item["name"] for item in items], ["z-已有 (1).txt", "z-已有 (2).txt", "first (1)"])
        self.assertEqual(items[0]["id"], items[1]["id"])
        for value in (items, fixture.first.compact(items), json.dumps(items[::-1], ensure_ascii=False)):
            with self.assertRaisesRegex(ValueError, "原始响应"):
                fixture.record(API, [], step, step.request(h), {**call, "text": fixture.first.compact({"ret": value})})
        for change in ({"typed": {}}, {"sources": {}}):
            with self.assertRaises(ValueError):
                fixture.record(API, [], step, step.request(h), {**call, **change})

    def test_first_sqlite_snapshot_after_object_check_and_before_return(self):
        request = [fixture.PUT, RID]
        client = SimpleNamespace(calls=1, peer=42, request=request)
        for queries in ({}, {"Branch": "SELECT 1"}):
            actions = []
            with self.subTest(queries=queries), TemporaryDirectory() as tmp:
                with (patch.object(probe, "Path", return_value=Path(tmp)),
                      patch.object(probe, "client_for", return_value=client),
                      patch.object(probe, "invoke", side_effect=lambda *_: (actions.append("rpc"), {})),
                      patch.object(probe.paths, "objects", side_effect=lambda: actions.append("objects") or {}),
                      patch.object(probe, "scratch", return_value=[]),
                      patch.object(probe.time, "sleep", side_effect=actions.append),
                      patch.object(probe.rpc, "sqlite_rows", side_effect=lambda q: actions.append(q) or {})):
                    result = probe.run({"pid": 42, "request": request, "inputs": [], "queries": queries})
                expected = ["objects", "rpc", "objects"]
                self.assertEqual(actions, expected + ([0.01, queries] if queries else []))
                self.assertEqual(result["rows"], {} if queries else None)

    def test_probe_rejects_changed_input_temporary_file_and_old_object(self):
        request = [fixture.MULTI, RID]
        payload = {"request": request, "pid": 42, "inputs": ["00", "", None]}
        client = SimpleNamespace(calls=1, peer=42, request=request)
        for fault in ("input", "temporary", "old-object", "peer", "repeated", None):
            def invoke(*_):
                if fault == "input":
                    (root / "0").write_bytes(b"other")
                return "raw", None

            client.peer = 43 if fault == "peer" else 42
            client.calls = 2 if fault == "repeated" else 1
            with self.subTest(fault=fault), TemporaryDirectory() as tmp:
                root = Path(tmp)
                old = {"a": "prior"}
                after = {"a": "changed"} if fault == "old-object" else {**old, "b": "new"}
                with (patch.object(probe, "Path", return_value=root),
                      patch.object(probe, "client_for", return_value=client),
                      patch.object(probe, "invoke", side_effect=invoke),
                      patch.object(probe.paths, "objects", side_effect=[old, after]),
                      patch.object(probe, "scratch", side_effect=[[], ["tmp"] if fault == "temporary" else []])):
                    if fault:
                        with self.assertRaises(ValueError):
                            probe.run(payload)
                    else:
                        result = probe.run(payload)
                        self.assertEqual(result["added"], ["b"])
                        self.assertEqual(result["sources"].keys(), {"0", "1"})
                        self.assertFalse(list(root.iterdir()))


class HistoryTests(unittest.TestCase):
    def test_old_head_two_parents_and_unchanged_retries(self):
        old = history("multi-root")
        merged = history("put-old-merge")
        self.assertEqual(merged.commits[-1]["parent_id"], old.head)
        self.assertEqual(merged.commits[-1]["second_parent_id"], REMOTE)
        self.assertEqual(merged.commits[-2]["commit_id"], REMOTE)
        self.assertEqual(merged.commits[-2]["parent_id"], old.seed)
        self.assertEqual(merged.commits[-1]["new_merge"], 1)
        self.assertNotIn("conflict", merged.commits[-1])
        same = history("put-current-same")
        self.assertEqual(same.objects, merged.objects)
        self.assertEqual(same.head, merged.head)
        self.assertEqual(STEPS["put-old-same"].request(same)[-1], old.seed)
        self.assertEqual(STEPS["put-current-same"].request(same)[-1], merged.head)
        with self.assertRaisesRegex(ValueError, "旧 head"):
            history("put-old-merge", remote=old.head)
        changed = history("put-empty")
        self.assertNotIn("new_merge", changed.commits[-1])
        self.assertIsNone(changed.commits[-1]["second_parent_id"])

    def test_failure_leaves_specific_indexed_input_and_retry_reuses_it(self):
        before, partial, retry = (history(label) for label in ("put-current", "multi-partial", "multi-retry"))
        self.assertEqual(partial.head, before.head)
        self.assertEqual(partial.objects.keys() - before.objects.keys(), {
            key("blocks", v1.sha1(b"retry")), key("fs", fixture.file_id(b"retry")),
        })
        self.assertEqual(retry.tree[("docs",)]["second"]["id"], v1.ZERO)
        self.assertEqual(Counter(k.split("/")[0] for k in retry.objects.keys() - partial.objects.keys()),
                         {"commits": 1, "fs": 2})
        step = STEPS["multi-partial"]
        for change, message in (({}, "残留对象"), ({"rows": {"other": True}}, "数据库")):
            server = Mock(evidence={"pid": 42})
            s = SimpleNamespace(history=history("put-current"), server=server, db=None, api=API,
                                rows={}, cases=[], frames=[], drained=Mock())
            server.run.return_value = {**response(step, s.history), **change}
            with self.assertRaisesRegex(ValueError, message):
                fixture.Session.write(s, step)

    def test_replacement_truncation_nfc_and_handoff(self):
        first = history("put-nfc")
        self.assertEqual((first.size, len(first.entries)), (335, 10))
        self.assertEqual(first.tree[("docs",)]["first"]["id"], fixture.file_id(b"winner"))
        self.assertNotIn("unused", first.tree[("docs",)])
        self.assertEqual(first.tree[("Café",)]["ń.txt"]["id"], "7f8f8b191b36484f6bb7f3a959163694b8dfaeff")
        self.assertIn('Added "long" and 1 more files.', [c["description"] for c in first.commits])
        final = history("c-put")
        self.assertEqual((final.size, len(final.entries)), (346, 11))
        self.assertTrue(first.objects.items() <= final.objects.items())
        self.assertEqual(Counter(k.split("/")[0] for k in final.objects), {"blocks": 14, "fs": 44, "commits": 18})
        self.assertEqual(final.commits[-2]["parent_id"], first.head)
        self.assertEqual(final.commits[-1]["parent_id"], final.commits[-2]["commit_id"])

    def test_full_export_requires_orphans_and_both_parents(self):
        h = history("c-put")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = root / "seafile-data/storage"
            for name, data in h.objects.items():
                target = storage / name
                target.parent.mkdir(exist_ok=True, parents=True)
                target.write_bytes(zlib.compress(data) if name.startswith("fs/") else data)
            other = storage / "commits/template/ab/cd"
            other.parent.mkdir(parents=True)
            other.write_bytes(b"system")
            template = h.verify(root)
            for data in (b"orphan", b"superseded", b"extra source"):
                target = storage / key("blocks", v1.sha1(data))
                target.unlink()
                with self.assertRaisesRegex(ValueError, "缺少"):
                    h.verify(root, template)
                target.write_bytes(data)
            merge = next(c for c in h.commits if c.get("new_merge"))
            path = storage / key("commits", merge["commit_id"])
            for field in ("parent_id", "second_parent_id"):
                path.write_bytes(json.dumps({**merge, field: h.seed}, ensure_ascii=False).encode())
                with self.assertRaisesRegex(ValueError, "父链"):
                    h.verify(root, template)

    def test_reject_clock_outside_window_and_repeated_name(self):
        for times in ((10, 10), (13, 12), (12, 15), (11.0, 12)):
            listings = {(): [{"obj-name": "docs", "mtime": times[1]}],
                        ("docs",): [{"obj-name": fixture.EXISTING, "mtime": times[0]}]}
            with self.assertRaisesRegex(ValueError, "窗口"):
                history("put-old-merge").publish(STEPS["put-empty"], [11, 15], 14, listings, [])
        duplicate = {"obj-name": "root", "mtime": 12}
        with self.assertRaisesRegex(ValueError, "重名"):
            history("put-bad-head").publish(STEPS["multi-root"], [11, 13], 12, {(): [duplicate] * 2}, [])

    def test_both_c_replays_precede_candidate(self):
        candidate = Mock()
        seed = SimpleNamespace(info={"process": {"container": "seed"}})

        def copy(index, decoded=None):
            return {"processes": [{"container": str(index)}], "input_sha256": "same",
                    "cases": [{"name": "multi-retry", "decoded": decoded}]}

        with patch.object(fixture.first, "prepare", return_value=seed):
            with patch.object(fixture, "run_copy", side_effect=[copy(1), copy(2, "fake")]) as run:
                with self.assertRaisesRegex(ValueError, "副本"):
                    fixture.run(API, "sqlite", candidate)
                self.assertEqual([call.args[3] for call in run.call_args_list], [None, None])
            with patch.object(fixture, "run_copy", side_effect=[copy(1), copy(2), copy(3)]) as run:
                self.assertTrue(fixture.run(API, "sqlite", candidate)["candidate_checked"])
                self.assertEqual([c.args[3] for c in run.call_args_list], [None, None, candidate])


if __name__ == "__main__":
    unittest.main()
