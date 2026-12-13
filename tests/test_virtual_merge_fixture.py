"""虚拟库分叉、动态对象、首个快照、收敛和独立副本的负对照。"""

from copy import deepcopy
import hashlib
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

if __package__:
    from . import read_rpc_matrix as rpc, virtual_merge_fixture as fx
else:
    import read_rpc_matrix as rpc
    import virtual_merge_fixture as fx

obj, v1 = fx.obj, fx.v1
API = SimpleNamespace(REVISION=fx.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())
ORIGIN = "00000000-0000-4000-8000-000000000001"
NESTED = "00000000-0000-4000-8000-000000000002"
# 锁定 C 的单次子库写入向量。提交散列不含库 ID、父 ID。
STAMP = 1797116782
PARENT = "ce3c2d598cf73cbba301b3ecb919ae5b71b0779a"
HEAD = "e90fb617b2b0dcb9258b4ff30ce545bd24ade47b"
ROOT = "b448b2faa1441ed8d95981e08cef85ee2cff7769"
FILE = "b54fe25e2fd45c197e1ff1fc3038876479aa680f"
CHILD = fx.WRITES["after_restart"][2]


def state():
    s = object.__new__(obj.State)
    s.files, s.objects, s.unchecked = {}, {}, set()
    s.origin, s.symbols = ORIGIN, {"origin": ORIGIN, "nested": NESTED}
    s.views = {"nested": dict(repo=NESTED, head=PARENT, root=v1.ZERO)}
    s.rows = {"Branch": [[1, NESTED, "master", PARENT]],
              "RepoInfo": [[1, NESTED, "nested", STAMP - 1, 1, 0, v1.OWNER, 0, None]],
              "RepoSize": [[1, NESTED, 0, PARENT]], "RepoFileCount": [[1, NESTED, 0]],
              "VirtualRepo": [[1, NESTED, ORIGIN, "/team/nested", "a" * 40]]}
    return s


def child_changes(parent=PARENT, store=ORIGIN, stamp=STAMP):
    entry = {"id": FILE, "mode": 0o100644, "modifier": obj.WRITER, "mtime": stamp, "name": "child.txt", "size": 5}
    tree = v1.fs_bytes({"dirents": [entry], "type": 3, "version": 1})
    commit = {"commit_id": HEAD, "root_id": ROOT, "repo_id": NESTED, "creator_name": obj.WRITER,
              "creator": v1.ZERO, "description": 'Added "child.txt"', "ctime": STAMP,
              "parent_id": parent, "second_parent_id": None, "repo_name": "nested", "repo_desc": "nested desc",
              "repo_category": None, "no_local_history": 1, "version": 1}
    return {obj.key("commits", NESTED, HEAD): json.dumps(commit).encode().hex(),
            obj.key("fs", store, ROOT): zlib.compress(tree).hex(),
            obj.key("fs", store, FILE): zlib.compress(v1.fs_bytes(v1.file_object(b"CHILD"))).hex(),
            obj.key("blocks", store, v1.sha1(b"CHILD")): b"CHILD".hex()}


def publish(s):
    return s.publish("nested", HEAD, obj.WRITER, 'Added "child.txt"', [STAMP, STAMP], direct=CHILD)


class StorageTest(unittest.TestCase):
    def test_child_has_private_commit_shared_fs_and_complete_parent_link(self):
        s = state()
        s.receive(child_changes())
        commit = publish(s)
        self.assertEqual(s.unchecked, set())
        self.assertEqual((commit["head"], commit["parent"], commit["root"]), (HEAD, PARENT, ROOT))
        self.assertEqual((commit["size"], commit["file_count"]), (5, 1))
        self.assertEqual(s.rows["RepoInfo"][0][6], obj.WRITER)
        self.assertEqual(s.rows["RepoSize"], [[1, NESTED, 5, HEAD]])
        for bad in (dict(store=NESTED), dict(parent="e" * 40), dict(stamp=STAMP - 1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                s = state()
                s.receive(child_changes(**bad))
                self.assertEqual(v1.commit_id(s.objects[obj.key("commits", NESTED, HEAD)]), HEAD)
                publish(s)

    def test_changed_block_duplicate_path_and_invalid_compressed_stream(self):
        changes = child_changes()
        path = obj.key("blocks", ORIGIN, v1.sha1(b"CHILD"))
        s = state()
        s.receive({**changes, path: b"OTHER".hex()})
        with self.assertRaisesRegex(ValueError, "blocks"):
            publish(s)
        with self.assertRaisesRegex(ValueError, "重复"):
            s.receive(changes)
        for ending in ("00", ""):
            path = obj.key("fs", ORIGIN, FILE)
            data = changes[path] + ending if ending else changes[path][:-2]
            with self.assertRaisesRegex(ValueError, "压缩"):
                state().receive({path: data})

    def test_conflict_preserves_origin_and_remote_metadata_and_does_not_rename_local(self):
        s = state()

        def tree(*entries):
            raw = v1.fs_bytes(dict(type=3, version=1, dirents=list(entries)))
            oid = v1.sha1(raw)
            s.objects[obj.key("fs", ORIGIN, oid)] = raw
            return oid

        def directory(name, root, mtime):
            return dict(name=name, id=root, mtime=mtime, mode=0o40000)

        name = "payload (SFConflict writer@example.test 2026-12-12-23-06-16).txt"
        local = dict(name="payload.txt", modifier=v1.OWNER, id="1" * 40, size=6, mtime=1797116772, mode=0o100644)
        remote = {**local, "modifier": obj.WRITER, "id": "2" * 40, "size": 7, "mtime": 1797116776}
        a = {**local, "name": "local.txt", "id": "3" * 40}
        b = {**remote, "name": "remote.txt", "id": "4" * 40}
        source = tree(directory("item", tree(local, a), 1797116772))
        s.views["origin"] = {"root": tree(directory("archive", source, STAMP))}
        s.views["archive"] = {"root": tree(directory("item", tree(b, remote), 1797116776))}
        merged = tree(b, local, {**remote, "name": name}, a)
        root = tree(directory("item", merged, 1797116772))
        self.assertEqual(s.merge("archive"), (root, 'Added or modified "local.txt" and 2 more files.\n',
                                              f'Added or modified "{name}" and 1 more files.\n'))
        self.assertEqual(s.symbols["source_conflict"], "/archive/item/" + name)
        del s.objects[obj.key("fs", ORIGIN, root)]
        tree(directory("item", merged, 1797116776))
        with self.assertRaisesRegex(ValueError, "fs"):
            s.merge("archive")


class ReconciliationTest(unittest.TestCase):
    def propagation(self):
        s = state()
        for table in ("Branch", "RepoInfo", "RepoSize", "RepoFileCount"):
            row = s.rows[table][0].copy()
            row[:2] = [2, ORIGIN]
            s.rows[table].append(row)
        s.views["origin"] = dict(repo=ORIGIN, head=PARENT)
        before = deepcopy(s.rows)
        s.receive(child_changes())
        view = publish(s)
        origin = {**view, "alias": "origin", "head": "b" * 40}
        for table in ("Branch", "RepoInfo", "RepoSize", "RepoFileCount"):
            s.rows[table][1][2:] = s.rows[table][0][2:]
        s.rows["Branch"][1][3] = s.rows["RepoSize"][1][3] = s.rows["VirtualRepo"][0][4] = origin["head"]
        return s, before, origin, view

    def test_delayed_branch_cannot_have_future_base_info_or_stats(self):
        s, before, origin, view = self.propagation()
        commits = [origin, view]
        initial = deepcopy(s.rows)
        for table in before:
            initial[table][0] = before[table][0]
        fx.immediate(before, initial, s, commits)
        fx.immediate(before, s.rows, s, commits)
        for tables in (("VirtualRepo",), ("RepoInfo",), ("RepoSize", "RepoFileCount")):
            bad = {**initial, **{table: s.rows[table] for table in tables}}
            with self.subTest(tables=tables), self.assertRaises(ValueError):
                fx.immediate(before, bad, s, commits)
        branch = {**initial, "Branch": s.rows["Branch"]}
        fx.immediate(before, branch, s, commits)
        with self.assertRaises(ValueError):
            fx.immediate(before, {**branch, "VirtualRepo": s.rows["VirtualRepo"]}, s, commits)
        fx.immediate(before, {**branch, "RepoInfo": s.rows["RepoInfo"]}, s, commits)

    def test_origin_cannot_precede_virtual_merge_commit(self):
        s, before, origin, view = self.propagation()
        direct = {**view, "head": "c" * 40, "creator": v1.OWNER}
        initial = deepcopy(before)
        initial["Branch"][0][3] = direct["head"]
        initial["RepoInfo"][0][3] = direct["ctime"]
        commits = [direct, view, origin]
        fx.immediate(before, initial, s, commits)
        fx.immediate(before, s.rows, s, commits)
        for table in ("Branch", "RepoInfo"):
            initial[table][1] = s.rows[table][1]
        with self.assertRaises(ValueError):
            fx.immediate(before, initial, s, commits)
        initial["Branch"][0][3] = view["head"]
        with self.assertRaises(ValueError):
            fx.immediate(before, initial, s, commits)
        initial["RepoInfo"][0] = s.rows["RepoInfo"][0]
        fx.immediate(before, initial, s, commits)

    def test_immediate_branch_required_and_two_stats_cannot_mix_versions(self):
        s = state()
        before = deepcopy(s.rows)
        s.receive(child_changes())
        commits = [publish(s)]
        initial = {**s.rows, "RepoSize": before["RepoSize"], "RepoFileCount": before["RepoFileCount"]}
        fx.immediate(before, initial, s, commits)
        fx.immediate(before, s.rows, s, commits)
        for bad in (before, {**initial, "RepoFileCount": s.rows["RepoFileCount"]},
                    {**initial, "SharedRepo": []}, {**initial, "RepoInfo": before["RepoInfo"]}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                fx.immediate(before, bad, s, commits)

    def test_propagation_requires_both_bases_advanced_and_all_stats_published(self):
        s = state()
        rows = deepcopy(s.rows)
        for i, alias in enumerate(("origin", "virtual"), 2):
            rid = ORIGIN if alias == "origin" else "sibling"
            s.views[alias] = dict(repo=rid, head=PARENT)
            rows["Branch"].append([i, rid, "master", HEAD])
            rows["RepoSize"].append([i, rid, 5, HEAD])
        rows["VirtualRepo"].append([2, "sibling", ORIGIN, "/team", HEAD])
        self.assertEqual(fx.pending(CHILD, s, rows), ["nested.Branch", "nested.base_commit"])
        rows["Branch"][0][3] = HEAD
        rows["VirtualRepo"][0][4] = HEAD
        rows["VirtualRepo"][1][4] = PARENT
        self.assertEqual(fx.pending(CHILD, s, rows), ["nested.RepoSize", "virtual.base_commit"])
        rows["RepoSize"][0][3] = rows["VirtualRepo"][1][4] = HEAD
        self.assertEqual(fx.pending(CHILD, s, rows), [])
        self.assertEqual(fx.pending(fx.WRITES["steps"][2], s, {}), [])

    def test_events_must_reference_origin_head_once_within_window(self):
        s = state()
        session = object.__new__(fx.Session)
        session.api, session.phase, session.state = API, "steps", s
        session.server, session.db, session.cases = Mock(), None, []
        msg = json.dumps(dict(msg_type="repo-update", repo_id=ORIGIN, commit_id=HEAD))
        commits = [dict(alias="origin", head=HEAD, ctime=STAMP)]

        def response(value):
            return dict(text=fx.first.compact({"ret": value}), typed={"ret": value})

        event = {"content": msg, "ctime": STAMP}
        with patch.object(fx.fx, "poll", return_value=s.rows):
            session.call = Mock(return_value=[response(event), response(None)])
            self.assertEqual(session.events(CHILD, commits, STAMP), [{**json.loads(msg), "ctime": STAMP}])
            for bad in ({"content": msg.replace(ORIGIN, NESTED)}, {"content": msg.replace(HEAD, PARENT)},
                        {"ctime": STAMP - 1}, {"ctime": STAMP + 1}):
                session.call = Mock(return_value=[response({**event, **bad}), response(None)])
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    session.events(CHILD, commits, STAMP)
            session.call = Mock(return_value=[response(event)] * 2)
            with self.assertRaisesRegex(ValueError, "drained"):
                session.events(CHILD, commits, STAMP)


class ProtocolTest(unittest.TestCase):
    def test_both_sides_conflict_rejection_and_handoff(self):
        steps, restart, handoff, verify = [fx.WRITES[p] for p in fx.PHASES]
        self.assertEqual([w.name for w in steps + restart if w.both], ["conflict", "disjoint"])
        self.assertEqual([w.changed for w in steps],
                         [("archive", "origin"), ("origin",), (), ()])
        self.assertEqual(steps[2].item()["raw"], {"ret": None, "err_code": 503, "err_msg": "file does not exist"})
        self.assertEqual(steps[3].item()["raw"], {"ret": obj.file_id(b"ORIGIN")})
        self.assertEqual(restart[-1].item()["request"],
                         [obj.PUT, "$virtual", v1.INPUT, "/nested", "child.txt", obj.WRITER, None])
        self.assertEqual([w.alias for w in handoff], ["origin", "nested"])
        self.assertFalse(verify)

    def test_original_pair_validated_before_candidate(self):
        copies = []
        candidate = Mock()

        def run_copy(api, seed, programs, factory, observe=None):
            self.assertIsNone(observe)
            copies.append(factory)
            return {"cases": []}

        with patch.object(fx, "prepare", return_value=SimpleNamespace(info={})), \
                patch.object(fx, "run_copy", run_copy), patch.object(fx, "compare") as compare:
            compare.side_effect = ValueError("C 自比失败")
            with self.assertRaisesRegex(ValueError, "自比失败"):
                fx.run(API, "sqlite", candidate)
            self.assertEqual(copies, [None, None])
            copies.clear()
            compare.side_effect = None
            self.assertTrue(fx.run(API, "mysql", candidate)["candidate_checked"])
            self.assertEqual(copies, [None, None, candidate])

    def test_missing_phase_duplicate_instance_or_different_snapshot_rejected(self):
        source = {"views": {}, "cases": [{}] * 21, "database_sha256": "db", "storage": {}, "process": {"container": "create"},
                  "processes": [{"container": "create"}, {"container": "fork"}]}
        seed = SimpleNamespace(info=source)
        phases = {p: {"before": {}, "views": {}, "writes": [{"name": w.name} for w in fx.WRITES[p]],
                      "storage": {}, "rows_sha256": "", "other_sha256": "", "counters_sha256": ""}
                  for p in fx.PHASES}
        cases = [{"name": f"{p}-{n}", "phase": p} for p, count in zip(fx.PHASES, (30, 62, 66, 30), strict=True)
                 for n in range(count)]
        copies = [dict(input_sha256=API.digest(["db", {}]), phases=deepcopy(phases), mysql_uuid=i,
                       cases=cases, processes=[{"container": f"{i}-{p}"} for p in fx.PHASES])
                  for i in range(2)]
        fx.compare(API, "mysql", seed, copies)
        for field in ("input_sha256", "processes", "mysql_uuid"):
            pair = deepcopy(copies)
            pair[1][field] = "different" if field == "input_sha256" else pair[0][field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                fx.compare(API, "mysql", seed, pair)
        copies[0]["phases"]["after_restart"]["before"]["origin"] = {"head": "changed"}
        with self.assertRaisesRegex(ValueError, "重启"):
            fx.compare(API, "mysql", seed, copies)
        del copies[0]["phases"]["after_restart"]
        with self.assertRaisesRegex(ValueError, "阶段"):
            fx.compare(API, "mysql", seed, copies)
        cases.pop()
        with self.assertRaisesRegex(ValueError, "协议调用"):
            fx.compare(API, "mysql", seed, copies)


if __name__ == "__main__":
    unittest.main()
