"""加密跨库回放的独立负对照。这里不启动服务，也不计作真实兼容回放。"""

from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import encrypted_transfer_fixture as f, read_rpc_matrix as rpc
else:
    import encrypted_transfer_fixture as f
    import read_rpc_matrix as rpc

m, p = f.model, f.p
API = SimpleNamespace(REVISION=f.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: sha256(path.read_bytes()).hexdigest())
CASES = {t.name: t for t in f.WRITES["steps"]}


def state():
    with TemporaryDirectory() as tmp:
        root, _, _ = f.keys.restore(API, Path(tmp), "sqlite", None)
        return m.State(API, root, None, f.keys.plan(API).symbols)


def fake_file(size, tag):
    file = m.plain_file(size)
    blocks = [dict(b, id=tag * 40, sha256=tag * 64) for b in file["blocks"]]
    return dict(file, blocks=blocks, id=m.v1.sha1(m.model.file_data(size, blocks)))


def delta(rid, file):
    raw = m.model.file_data(file["size"], file["blocks"])
    return {m.path("fs", rid, file["id"]): {"fs": raw.decode(), "sha256": "0" * 64},
            **{m.path("blocks", rid, b["id"]): {"sha256": b["sha256"]} for b in file["blocks"]}}


class PlanTest(unittest.TestCase):
    def test_frozen_input_all_six_versions_and_directions(self):
        initial = state()
        self.assertEqual(initial.views["plain"]["version"], 0)
        self.assertEqual([initial.views[a]["version"] for a in p.ALIASES], [1, 2, 3, 4, 2, 4])
        for alias in p.ALIASES:
            entering = CASES["encrypt-" + alias]
            outgoing = CASES["decrypt-" + alias]
            rewrapped = CASES["rewrap-" + alias]
            self.assertEqual((entering.src, entering.dst, outgoing.src, outgoing.dst), ("plain", alias, alias, "plain"))
            self.assertEqual(rewrapped.changed, (rewrapped.dst, alias))
            self.assertNotEqual(entering.sources, CASES["encrypt-" + rewrapped.dst].sources)
        self.assertEqual({(t.move, t.mode) for t in f.HOT if not t.reason},
                         {(True, "sync"), (True, "tracked"), (False, "sync"), (False, "tracked")})
        self.assertEqual(sum(f.LENGTHS), 516)
        self.assertEqual([len(f.WRITES[phase]) for phase in f.PHASES], [35, 0, 3, 0])

    def test_user_cache_checks_precede_name_validation(self):
        locked, opened = CASES["locked-before-name"], CASES["unlocked-empty-name"]
        self.assertEqual(locked.item()["request"], opened.item()["request"])
        self.assertEqual(locked.status()["raw"]["ret"]["failed-reason"], f.INTERNAL)
        self.assertEqual(opened.status()["raw"]["ret"]["failed-reason"], "Invalid arguments")
        denied, allowed = CASES["destination-only"], CASES["other-unlocked"]
        for tx in (denied, allowed):
            self.assertEqual(tx.item()["request"][-3:], ["$other", 1, 0])
        self.assertEqual(denied.changed, ())
        self.assertEqual(allowed.changed, ("v2",))
        self.assertEqual(CASES["locked-destination"].item()["raw"]["err_msg"], "Failed to copy")
        self.assertEqual(CASES["locked-source"].item()["raw"]["err_msg"], "Failed to move")

    def test_failure_or_cancel_keeps_only_completed_first_file(self):
        for name, progress in (("missing-folder", (1, 1)), ("cancel-encrypted-move", (1, 2))):
            tx = CASES[name]
            self.assertEqual(tx.progress, progress)
            self.assertEqual(tx.status()["raw"]["ret"]["canceled"], name.startswith("cancel"))
            current = state()
            before = deepcopy(current.views)
            source, target = fake_file(33, "1"), fake_file(33, "2")
            current.expected[tx.src][33] = source
            current.expected[tx.dst][33] = target
            current.entries[tx.src]["seed.bin"] = dict(id=source["id"], size=33, name="seed.bin", mtime=123)
            with self.assertRaisesRegex(ValueError, "blocks"):
                deepcopy(current).apply(tx, {}, [])
            current.receive(delta(current.symbols[tx.dst], target))
            self.assertEqual(current.apply(tx, {}, []), [])
            self.assertEqual(current.unchecked, {})
            self.assertEqual(current.indexed[tx.dst], [target])
            self.assertEqual(current.views, before)
            self.assertIn("seed.bin", current.entries[tx.src])
            self.assertNotIn(tx.names[0], current.entries[tx.dst])

    def test_cancel_guards_the_second_source_file(self):
        session = object.__new__(f.Session)
        session.state = state()
        tx = CASES["cancel-encrypted-move"]
        entry = session.state.entries["v1"]["sealed.txt"]
        self.assertEqual(tx.sources[1], entry["name"])
        self.assertEqual(session.guard(tx), m.path("fs", session.state.symbols["v1"], entry["id"]))

    def test_locked_error_checks_the_raw_frame_and_decoded_error(self):
        case = CASES["locked-source"].item()
        original = dict(text=f.files.first.compact(case["raw"]), typed=case["python"], inspect={})
        symbols = {"v1": "source", "plain": "destination", "owner": "user"}
        for changed in (dict(text=original["text"] + " "), dict(typed={"error": "Failed to copy"})):
            with self.assertRaises(ValueError):
                f.cross.create.record(API, "steps", case, symbols, {**original, **changed})

    def test_compare_rejects_skipped_lease_and_missing_phase_calls(self):
        seed = SimpleNamespace(info={"database_sha256": "db", "storage": {}, "views": {},
                                     "process": {"container": "source"}, "cases": [{}] * 41})
        phases, cases = {}, []
        for phase, count in zip(f.PHASES, f.LENGTHS, strict=True):
            cases.extend(dict(phase=phase, name=f"{phase}-{i}") for i in range(count))
            writes = [dict(name=t.name, task=t.status()["raw"]["ret"] if t.task else None,
                           lease_break=t.reason == "canceled", commits=[dict(alias=a) for a in t.changed])
                      for t in f.WRITES[phase]]
            phases[phase] = dict(before={}, views={}, files={}, writes=writes, storage={}, rows_sha256="db",
                                 other_sha256="other", counters_sha256="counters")
        report = dict(phases=phases, cases=cases, input_sha256=API.digest(["db", {}]),
                      processes=[{"container": phase} for phase in f.PHASES])
        self.assertEqual(f.compare(API, "sqlite", seed, [report]), API.digest(cases))
        with self.assertRaisesRegex(ValueError, "固定调用"):
            f.compare(API, "sqlite", seed, [dict(report, cases=cases[:-1])])
        cancel, = [w for w in phases["steps"]["writes"] if w["lease_break"]]
        cancel["lease_break"] = False
        with self.assertRaisesRegex(ValueError, "取消时序"):
            f.compare(API, "sqlite", seed, [report])

    def test_candidate_cannot_run_before_two_matching_originals(self):
        candidate = Mock()
        with patch.object(f, "prepare", return_value=Mock()), patch.object(f, "run_copy") as run, \
                patch.object(f, "compare", side_effect=ValueError("自比失败")):
            with self.assertRaisesRegex(ValueError, "自比失败"):
                f.run(API, "sqlite", candidate)
            self.assertEqual([call.args[-1] for call in run.call_args_list], [None, None])


class ObjectTest(unittest.TestCase):
    def test_plaintext_blocks_and_empty_files(self):
        wide = m.plain_file(p.LARGE)
        self.assertEqual([b["size"] for b in wide["blocks"]], [p.BLOCK, 19])
        self.assertEqual(wide["blocks"][-1]["id"], m.v1.sha1(p.sample(p.LARGE)[p.BLOCK:]))
        self.assertNotEqual(wide["blocks"][-1]["id"], m.v1.sha1(p.sample(19)))
        current = state()
        self.assertEqual(current.materialize("plain", 0, upload=True), m.v1.ZERO)
        with self.assertRaisesRegex(ValueError, "文件或目录"):
            current.materialize("plain", 0)
        file = fake_file(0, "0")
        current.receive(delta(current.symbols["plain"], file))
        self.assertEqual(current.materialize("plain", 0), file["id"])
        self.assertNotEqual(file["id"], m.v1.ZERO)
        self.assertFalse(current.unchecked)

    def test_wrong_store_stale_source_or_reused_ciphertext_is_rejected(self):
        current = state()
        tx = CASES["other-unlocked"]
        source, dest = fake_file(33, "1"), fake_file(33, "2")
        current.expected[tx.src][33], current.expected[tx.dst][33] = source, dest
        entry = dict(name="seed.bin", id=source["id"], size=33, mtime=4)
        src, dst = (current.symbols[a] for a in (tx.src, tx.dst))
        with self.assertRaisesRegex(ValueError, "来源条目"):
            current.copy_entry(tx, dict(entry, id=dest["id"]), "target")
        changed = delta(dst, dest)
        changed[m.path("blocks", dst, dest["blocks"][0]["id"])]["sha256"] = "3" * 64
        for wrong in (delta(src, dest), delta(dst, source), changed):
            trial = deepcopy(current)
            trial.receive(wrong)
            with self.assertRaisesRegex(ValueError, "blocks"):
                trial.copy_entry(tx, entry, "target")
        current.receive(delta(dst, dest))
        self.assertEqual(current.copy_entry(tx, entry, "target"),
                         dict(entry, id=dest["id"], modifier=current.symbols["other"], name="target"))
        with self.assertRaisesRegex(ValueError, "旧对象"):
            current.receive(delta(dst, dest))

    def test_same_commit_id_does_not_allow_forged_parent(self):
        current = state()
        rid, actor = current.symbols["plain"], current.symbols["owner"]
        previous = current.commits["plain"]
        obj = dict(previous, creator_name=actor, creator=m.v1.ZERO, ctime=100, description="test",
                   parent_id=previous["commit_id"])
        obj["commit_id"] = head = m.v1.commit_id(json.dumps(obj).encode())
        altered = json.dumps(dict(obj, parent_id="0" * 40)).encode()
        self.assertEqual(m.v1.commit_id(altered), head)
        rows = deepcopy(current.rows)
        m.target(rows, "Branch", rid)[3] = head
        m.target(rows, "RepoInfo", rid)[3] = 100
        current.receive({m.path("commits", rid, head): {"sha256": sha256(altered).hexdigest()}})
        with self.assertRaisesRegex(ValueError, "commits"):
            current.publish("plain", rows, "test", [99, 101], actor)


if __name__ == "__main__":
    unittest.main()
