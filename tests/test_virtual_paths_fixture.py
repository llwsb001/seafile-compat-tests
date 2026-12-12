"""虚拟库路径变更负对照。只写临时对象和内存中的行。"""

from copy import deepcopy
import hashlib
import json
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

if __package__:
    from . import virtual_paths_fixture as fixture
else:
    import virtual_paths_fixture as fixture

model, rpc, fx = fixture.model, fixture.rpc, fixture.fx
API = SimpleNamespace(REVISION=fx.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())


def state():
    rows = {name: [] for name in fx.first.TABLES}
    ids, tree, commits = {}, {}, {}
    for path in ("/team", "/team/nested", "/plain", "/archive", "/archive/item",
                 "/archive/sibling", "/archive/sibling/deeper"):
        p = PurePosixPath(path)
        tree[p] = {"name": p.name, "mode": 0o40000, "mtime": 1, "id": fx.v1.ZERO}
    payload = {"name": "payload.txt", "mode": 0o100644, "size": 69, "id": fx.FILE,
               "mtime": 1, "modifier": fx.share.OWNER}
    tree[PurePosixPath("/archive/item/payload.txt")] = payload
    leaf = fx.v1.sha1(fx.v1.fs_bytes({"type": 3, "version": 1, "dirents": [payload]}))
    tree[PurePosixPath("/archive/item")]["id"] = leaf
    for i, alias in enumerate(("origin", "doc", "deep", "empty"), 1):
        rid = ids[alias] = f"00000000-0000-4000-8000-{i:012d}"
        name = PurePosixPath(model.PATHS[alias]).name if alias != "origin" else model.TITLE
        obj = commits[alias] = fixture.create.initial_commit(rid, leaf if alias == "doc" else fx.v1.ZERO,
                                                            name, name, 1)
        head = obj["commit_id"]
        rows["Branch"].append([i, rid, "master", head])
        rows["RepoInfo"].append([i, rid, name, 1, 1, 0, fx.share.OWNER, 0, None])
        rows["RepoSize"].append([i, rid, 69 if alias in ("origin", "doc") else 0, head])
        rows["RepoFileCount"].append([i, rid, int(alias in ("origin", "doc"))])
        if alias != "origin":
            rows["VirtualRepo"].append([i, rid, ids["origin"], model.PATHS[alias], commits["origin"]["commit_id"]])
            rows["SharedRepo"].append([i, rid, fx.share.OWNER, fx.share.READER, "r"])
            rows["RepoGroup"].append([i, rid, 2, fx.share.OWNER, "rw"])
    return model.State(SimpleNamespace(rows=rows, counters={}, symbols=ids, tree=tree, commits=commits, files={}))


def apply(s, index):
    _, method, old, new = (*fixture.CHANGES, fixture.HANDOFF)[index]
    stamp = 10 + index * 2
    return s.apply(method, old, new, {"team": stamp, "shelf": stamp}, stamp, stamp + 1)


class VirtualPathsTest(unittest.TestCase):
    def test_setup_and_handoff_requests(self):
        items = fixture.setup_steps()
        self.assertEqual((len(items), sum(x["frozen"] for x in items)), (12, 2))
        self.assertEqual([x["request"][2] for x in items if x["request"][0] == "share_subdir_to_user"],
                         ["/archive/item", "/archive/sibling/deeper", "/team/nested"])
        self.assertEqual(fixture.request(*fixture.CHANGES[3][1:]),
                         ["seafile_del_file", "$origin", "/shelf", '["sibling"]', "$owner"])
        self.assertEqual(fixture.request(*fixture.HANDOFF[1:]),
                         ["seafile_move_file", "$origin", "/shelf", '["docs"]', "$origin",
                          "/team", '["relay"]', 0, "$owner", 0, 1])
        with self.assertRaisesRegex(ValueError, "跨目录"):
            fixture.request(fixture.RENAME, "/a", "/b/c")
        with patch.dict(fixture.create.plan.__globals__, REQUESTS="bad"), self.assertRaisesRegex(ValueError, "摘要"):
            fixture.setup_steps()

    def test_only_direct_change_publishes_a_view_commit(self):
        s = state()
        initial = s.views()
        for index, alias, path in ((0, "doc", "/archive/docs"), (1, "empty", "/team/renamed")):
            head = apply(s, index)
            view = s.views()[alias]
            self.assertEqual((view["path"], view["base"], view["desc"]), (path, head, "Changed library name"))
            self.assertEqual(view["parent"], initial[alias]["head"])
            self.assertEqual(view["size_head"], initial[alias]["head"])
            self.assertEqual(view["root"], initial[alias]["root"])
            self.assertNotEqual(view["head"], view["parent"])
        direct = s.views()
        head = apply(s, 2)
        self.assertEqual(s.views()["doc"], {**direct["doc"], "path": "/shelf/docs", "base": head})
        self.assertEqual(s.views()["deep"], {**initial["deep"], "path": "/shelf/sibling/deeper", "base": head})
        self.assertEqual(s.views()["empty"], direct["empty"])
        self.assertEqual(fx.target(s.rows, "RepoSize", s.origin)[3], initial["doc"]["base"])

    def test_deletion_keeps_file_counts_and_move_keeps_data(self):
        for keys in ({}, {"GarbageRepos": 21}):
            s = state()
            s.keys = keys
            for i in range(3):
                apply(s, i)
            counts = deepcopy(s.rows["RepoFileCount"])
            doc = s.views()["doc"]
            for index, alias in ((3, "deep"), (4, "empty")):
                head = apply(s, index)
                self.assertEqual(fx.target(s.rows, "RepoSize", s.origin)[3], head)
                self.assertNotIn(alias, s.views())
                for table in ("VirtualRepo", "RepoSize", "Branch", "RepoInfo", "SharedRepo", "RepoGroup"):
                    self.assertFalse(any(r[1] == s.ids[alias] for r in s.rows[table]), table)
            self.assertEqual(s.rows["RepoFileCount"], counts)
            self.assertEqual(s.rows["GarbageRepos"], [[21 if keys else 1, s.ids["deep"]],
                                                      [22 if keys else 2, s.ids["empty"]]])
            self.assertFalse(s.rows["RepoTrash"])
            prior = apply(s, 5)
            self.assertEqual(s.views(), {"doc": doc})
            before = set(s.added)
            moved = apply(s, 6)
            self.assertEqual(len([p for p in s.added.keys() - before if p.startswith("fs/")]), 3)
            self.assertEqual(s.commits["origin"]["parent_id"], prior)
            self.assertEqual(s.views()["doc"]["base"], moved)
            self.assertEqual(s.views()["doc"]["parent"], doc["head"])
            self.assertEqual(s.views()["doc"]["root"], doc["root"])
            self.assertEqual(s.tree[PurePosixPath("/team/relay/payload.txt")]["id"], fx.FILE)
            self.assertNotIn(PurePosixPath("/shelf/docs"), s.tree)

    def test_partial_publication_and_bad_keys_are_distinct(self):
        s = state()
        before = deepcopy(s.rows)
        head = apply(s, 0)
        with self.assertRaisesRegex(ValueError, "Branch"):
            model.transition(before, s.rows, before, s.origin)
        pending = deepcopy(before)
        for table in ("Branch", "RepoInfo"):
            fx.target(pending, table, s.origin)[:] = fx.target(s.rows, table, s.origin)
        self.assertFalse(model.transition(before, s.rows, pending, s.origin))
        args = (state(), "/archive/item", "/archive/docs", fixture.RENAME, head)
        self.assertFalse(fixture.ready(pending, *args))
        pending["VirtualRepo"] = s.rows["VirtualRepo"]
        self.assertFalse(fixture.ready(pending, *args))
        self.assertTrue(fixture.ready(s.rows, *args))
        self.assertTrue(model.transition(before, s.rows, s.rows, s.origin))
        for table, column in (("SharedRepo", 0), ("RepoGroup", 4), ("RepoSize", 3), ("VirtualRepo", 4)):
            bad = deepcopy(s.rows)
            fx.target(bad, table, s.ids["doc"])[column] = -1
            with self.assertRaisesRegex(ValueError, table):
                model.transition(before, s.rows, bad, s.origin)

    def test_commit_id_alone_does_not_verify_parent_name_or_description(self):
        s = state()
        apply(s, 0)
        with TemporaryDirectory() as tmp, patch.object(fx.sql, "stopped", return_value=(s.rows, "schema", {})):
            root = Path(tmp)
            storage = root / "seafile-data/storage"
            for key, data in s.added.items():
                path = storage / key
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(zlib.compress(data) if key.startswith("fs/") else data)
            s.export(API, root, None, "schema")
            obj = s.commits["doc"]
            oid = obj["commit_id"]
            path = storage / "commits" / s.ids["doc"] / oid[:2] / oid[2:]
            for key in ("parent_id", "repo_name", "repo_desc"):
                path.write_bytes(json.dumps({**obj, key: "bad"}).encode())
                self.assertEqual(fx.v1.commit_id(path.read_bytes()), oid)
                with self.assertRaisesRegex(ValueError, "父链"):
                    s.export(API, root, None, "schema")
            path.write_bytes(json.dumps(obj).encode())
            (storage / "unexpected").write_bytes(b"extra")
            with self.assertRaisesRegex(ValueError, "对象集合"):
                s.export(API, root, None, "schema")

    def test_real_request_decode_and_response_format_checked_before_masking(self):
        s = state()
        server = Mock(evidence=dict.fromkeys(("pid", "binary", "sha256", "config")))
        session = fixture.Session(API, s, server, None, "steps", [])
        req = ["check_permission", "$doc", fx.share.READER]
        digest = API.digest(fx.cc.substitute(req, s.ids))
        call = {"request": digest, "text": '{"ret":"r"}', "typed": {"ret": "r"}}
        for change in ({"request": "bad"}, {"typed": {"ret": "rw"}}):
            server.run.return_value = [{**call, **change}]
            with self.assertRaises(ValueError):
                session.batch([req])
        server.run.return_value = [{**call, "text": '{"ret": "r"}'}]
        result, = session.batch([req])
        with self.assertRaisesRegex(ValueError, "字节"):
            session.record("reader", result, {"ret": "r"})

    def test_candidate_not_started_before_self_comparison(self):
        candidate = Mock()
        with patch.object(fixture, "prepare", return_value=Mock()), patch.object(fixture, "run_copy") as run, \
                patch.object(fixture, "compare", side_effect=ValueError("原版不一致")):
            with self.assertRaisesRegex(ValueError, "原版不一致"):
                fixture.run(API, "sqlite", candidate)
        self.assertEqual([c.args[-1] for c in run.call_args_list], [None, None])
        candidate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
