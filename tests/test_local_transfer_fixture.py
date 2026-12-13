"""复制移动的负对照。只构造内存对象和模拟的响应，不启动服务。"""

from collections import Counter
from copy import deepcopy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

if __package__:
    from . import local_transfer_fixture as fixture
else:
    import local_transfer_fixture as fixture

obj, rpc = fixture.obj, fixture.paths.rpc
v1, key = obj.v1, obj.merge.key
ORIGIN = "00000000-0000-4000-8000-000000000001"
DOC = "00000000-0000-4000-8000-000000000002"
PARENT, OLD_DOC = "a" * 40, "b" * 40
OVERWRITE = fixture.WRITES["steps"][4]
INTO, OUT, RENAME, SHARE = fixture.WRITES["after_restart"][2:]


def rows():
    return {"Branch": [[1, ORIGIN, "master", PARENT], [2, DOC, "master", OLD_DOC]],
            "RepoInfo": [[1, ORIGIN, "source", 10, 1, 0, v1.OWNER, 0, None],
                         [2, DOC, "item", 10, 1, 0, v1.OWNER, 0, None]],
            "RepoSize": [[1, ORIGIN, 69, PARENT], [2, DOC, 0, OLD_DOC]],
            "RepoFileCount": [[1, ORIGIN, 2], [2, DOC, 0]],
            "VirtualRepo": [[1, DOC, ORIGIN, "/archive/item", PARENT]],
            "SharedRepo": [[1, DOC, v1.OWNER, "reader@example.test", "r"]]}


def state():
    s = object.__new__(obj.State)
    s.rows, s.files, s.objects = rows(), {}, {}
    s.origin = ORIGIN
    s.symbols = s.ids = {"origin": ORIGIN, "doc": DOC}
    s.views = {"origin": dict(repo=ORIGIN, name="source", desc="files", head=PARENT),
               "doc": dict(repo=DOC, name="item", head=OLD_DOC, base=PARENT)}
    return s


def overwrite_objects(*, parent=PARENT, store=ORIGIN, omit_middle=False, stamp=19, mtime=5):
    """原文件移动到已有空文件上。目标目录先改，删除源文件后空目录必须回到全零根。"""
    s, added = state(), {}
    del s.views["doc"]

    def fs(*entries, new=False, omitted=False):
        data = v1.fs_bytes({"type": 3, "version": 1, "dirents": list(entries)})
        oid = v1.sha1(data)
        if new and not omitted:
            added[key("fs", store, oid)] = zlib.compress(data).hex()
        elif not new:
            s.objects[key("fs", ORIGIN, oid)] = data
        return oid

    src = dict(name="Café.txt", mode=0o100644, mtime=5, size=69, id=fixture.fx.FILE, modifier=fixture.WRITER)
    existing = dict(src, name="target.txt", size=0, id=v1.ZERO)
    plain = dict(name="plain", id=fs(src), mtime=6, mode=0o40000)
    team = dict(name="team", id=fs(existing), mtime=7, mode=0o40000)
    s.views["origin"]["root"] = fs(team, plain)
    moved = dict(src, name="target.txt", modifier=v1.OWNER, mtime=mtime)
    new_team = dict(team, id=fs(moved, new=True), mtime=stamp)
    fs(new_team, plain, new=True, omitted=omit_middle)
    root = fs(new_team, dict(plain, id=v1.ZERO, mtime=20), new=True)
    commit = fixture.create.initial_commit(ORIGIN, root, "source", "files", 21)
    commit.update(description='Moved "Café.txt"', parent_id=parent)
    head = commit["commit_id"] = v1.commit_id(json.dumps(commit).encode())
    added[key("commits", ORIGIN, head)] = json.dumps(commit, ensure_ascii=False).encode().hex()
    s.receive(added)
    final = rows()
    final["Branch"][0][3] = final["RepoSize"][0][3] = head
    final["RepoFileCount"][0][2] = 1
    final["RepoInfo"][0][3] = 21
    return s, final


class LocalTransferTest(unittest.TestCase):
    def test_wire_names_flags_and_commit_order(self):
        _, normalize, duplicate, batch, overwrite, _ = fixture.WRITES["steps"]
        self.assertEqual(normalize.request()[5:7], ["plain///", '["Cafe\\u0301.txt"]'])
        self.assertEqual(duplicate.actual, ("Café (1).txt", "copy.txt"))
        self.assertEqual(json.loads(duplicate.request()[6]), ["Café.txt", "copy.txt"])
        self.assertEqual(batch.request()[-4:], [0, v1.OWNER, 1, 0])
        self.assertEqual(overwrite.request()[-4:], [1, v1.OWNER, 0, 1])
        self.assertEqual(INTO.order, ["doc", "origin", "origin"])
        self.assertEqual(OUT.order, ["origin", "doc", "origin"])
        self.assertEqual(RENAME.order, ["doc", "origin"])
        self.assertEqual(SHARE.order, ["origin", "doc"])
        self.assertEqual(obj.title("Added", duplicate.dst_names, {}), 'Added "Café.txt" and 1 more files')
        self.assertEqual(obj.title("Moved", batch.src_names, {}), 'Moved "Café (1).txt" and 1 more files')

    def test_validation_precedence_and_missing_destinations(self):
        errors = {name: (req, expected) for name, req, expected in fixture.failures()}
        self.assertEqual(len(errors), 50)
        self.assertEqual(Counter(value["err_code"] for _, value in errors.values()), {503: 41, 516: 2, 500: 7})
        for method in ("copy", "move"):
            request, raw = errors[method + "-null-first"]
            self.assertEqual((request[1], request[6], raw["err_msg"]), ("bad", None, "Argument should not be null"))
            self.assertEqual(errors[method + "-src-missing"][1]["err_msg"], "File absent does not exist")
            self.assertEqual(errors[method + "-dst-view-dir"][1]["err_code"], 500)
        self.assertEqual(errors["move-dst-dir"][1]["err_msg"], "move file failed")
        self.assertEqual(errors["copy-dst-dir"][1]["err_msg"], "Failed to cp file")

    def test_move_checks_intermediate_root_owner_time_and_storage(self):
        s, final = overwrite_objects()
        commit, = s.apply(OVERWRITE, final, [19, 21], 22)
        self.assertEqual(s.unchecked, set())
        self.assertEqual(s.rows, final)
        self.assertEqual((commit["size"], commit["file_count"]), (69, 1))
        self.assertEqual(s.child(commit["root"], "plain"), v1.ZERO)
        self.assertEqual(s.child(commit["root"], "team/target.txt"), fixture.fx.FILE)
        for args in (dict(omit_middle=True), dict(store=DOC), dict(stamp=18), dict(mtime=19)):
            with self.subTest(args=args), self.assertRaises(ValueError):
                bad, final = overwrite_objects(**args)
                bad.apply(OVERWRITE, final, [19, 21], 22)

    def test_unchanged_commit_hash_does_not_hide_wrong_parent(self):
        s, final = overwrite_objects(parent=OLD_DOC)
        self.assertEqual(final["Branch"], overwrite_objects()[1]["Branch"])
        with self.assertRaisesRegex(ValueError, "父链"):
            s.apply(OVERWRITE, final, [19, 21], 22)

    def test_stats_and_base_cannot_get_ahead_of_publication(self):
        s, before = state(), rows()
        first, updated, merged = "c" * 40, "d" * 40, "e" * 40

        def commit(alias, head, stamp, count, automatic):
            return dict(alias=alias, head=head, creator=v1.OWNER, ctime=stamp, size=count * 69,
                        file_count=count, automatic=automatic, description="write")

        commits = [commit("doc", updated, 11, 1, False), commit("origin", first, 12, 0, False),
                   commit("origin", merged, 13, 1, True)]
        direct = rows()
        direct["Branch"][0][3], direct["Branch"][1][3] = first, updated
        direct["RepoInfo"][0][3], direct["RepoInfo"][1][3] = 12, 11
        s.rows = deepcopy(direct)
        s.rows["Branch"][0][3] = s.rows["VirtualRepo"][0][4] = merged
        s.rows["RepoInfo"][0][3] = 13
        s.rows["RepoSize"][0][2:], s.rows["RepoSize"][1][2:] = [69, merged], [69, updated]
        s.rows["RepoFileCount"][0][2] = s.rows["RepoFileCount"][1][2] = 1
        self.assertIsNone(s.pending(INTO, s.rows))
        self.assertEqual(s.pending(INTO, {**s.rows, "VirtualRepo": before["VirtualRepo"]}), "doc.base_commit")
        fixture.immediate(before, direct, s, commits)
        fixture.immediate(before, s.rows, s, commits)
        fixture.immediate(before, {**direct, "Branch": s.rows["Branch"]}, s, commits)
        for tab in ("RepoInfo", "VirtualRepo", "RepoSize", "RepoFileCount"):
            with self.subTest(tab=tab), self.assertRaises(ValueError):
                fixture.immediate(before, {**direct, tab: s.rows[tab]}, s, commits)
        for missing in (0, 1):
            bad = deepcopy(direct)
            bad["Branch"][missing] = before["Branch"][missing]
            with self.assertRaises(ValueError):
                fixture.immediate(before, bad, s, commits)

    def test_move_share_preserves_old_stats_and_updates_path_before_name(self):
        s, before, immediate = state(), rows(), rows()
        immediate["Branch"][0][3] = "c" * 40
        immediate["RepoInfo"][0][3] = 11
        s.rows = deepcopy(immediate)
        s.rows["VirtualRepo"][0][3:] = ["/team/relay", "c" * 40]
        s.rows["Branch"][1][3] = "d" * 40
        s.rows["RepoInfo"][1][2:4] = ["relay", 12]
        s.rows["RepoSize"][0][3] = "c" * 40
        direct = dict(alias="origin", head="c" * 40, ctime=11, size=69, file_count=2,
                      creator=v1.OWNER, description='Moved directory "item"', automatic=False)
        commits = [direct, dict(alias="doc", head="d" * 40, automatic=True, description=obj.RENAME)]
        self.assertIsNone(s.pending(SHARE, s.rows))
        fixture.immediate(before, {**immediate, "VirtualRepo": s.rows["VirtualRepo"]}, s, commits)
        fixture.immediate(before, s.rows, s, commits)
        with self.assertRaises(ValueError):
            fixture.immediate(before, {**immediate, "Branch": s.rows["Branch"]}, s, commits)
        bad = deepcopy(s.rows)
        bad["RepoSize"][1][3] = "d" * 40
        with self.assertRaisesRegex(ValueError, "统计"):
            fixture.immediate(before, bad, s, commits)

    def test_origin_events_must_be_in_order_and_exhausted(self):
        commits = [dict(alias="doc"), dict(alias="origin", head=PARENT, ctime=8, automatic=False),
                   dict(alias="origin", head=OLD_DOC, ctime=10, automatic=True)]
        session = object.__new__(fixture.Session)
        session.state = state()
        session.cases, session.phase = [], "steps"
        session.api = SimpleNamespace(canonical=rpc.canonical, digest=rpc.canonical)

        def event(head, stamp):
            msg = dict(msg_type="repo-update", repo_id=ORIGIN, commit_id=head)
            raw = {"ret": {"content": json.dumps(msg), "ctime": stamp} if head else None}
            return {"request": fixture.POP, "text": fixture.first.compact(raw), "typed": raw}

        calls = [event(PARENT, 9), event(OLD_DOC, 11), event(None, None)]
        session.batch = Mock(return_value=calls)
        self.assertEqual(len(session.events(INTO, commits, 9, 12)), 2)
        for bad in (calls[::-1], [calls[1], calls[0], calls[2]], [*calls[:2], calls[0]],
                    [event(PARENT, 10), *calls[1:]]):
            session.batch.return_value = bad
            with self.assertRaises(ValueError):
                session.events(INTO, commits, 9, 12)

    def test_candidate_waits_for_two_successful_originals(self):
        candidate = Mock()
        api = SimpleNamespace(REVISION=fixture.share.REVISION, file_sha256=lambda _: fixture.fx.PAYLOAD)
        seed = SimpleNamespace(info={})
        with patch.object(fixture.paths, "prepare", return_value=seed), patch.object(obj, "State"), \
                patch.object(fixture, "run_copy") as run, patch.object(fixture, "compare", side_effect=ValueError):
            with self.assertRaises(ValueError):
                fixture.run(api, "sqlite", candidate)
        self.assertEqual([call.args[-1] for call in run.call_args_list], [None, None])
        candidate.assert_not_called()


def incoming_objects(change, sync_first, fork, *, wrong_parent=False, wrong_tree=False, tamper_merge=False):
    """两个发布顺序均构造线性及双亲向量。分叉时第二亲本可比先发布的提交更早创建。"""
    s = state()
    added = {}
    top, leaf = ("archive", "item") if change == INTO else ("team", "relay")
    size, file_id = (69, fixture.fx.FILE) if change == INTO else (0, v1.ZERO)
    path = f"/{top}/{leaf}"
    s.rows["VirtualRepo"][0][3] = path
    s.rows["RepoSize"][0][2] = size
    s.rows["RepoInfo"][1][2] = leaf
    s.views["doc"].update(path=path, root=v1.ZERO, name=leaf, desc="share")

    def tree(*entries, old=False):
        ordered = sorted(entries, key=lambda e: e["name"], reverse=True)
        data = v1.fs_bytes(dict(dirents=ordered, type=3, version=1))
        oid = v1.sha1(data)
        if old:
            s.objects[key("fs", ORIGIN, oid)] = data
        else:
            added[key("fs", ORIGIN, oid)] = zlib.compress(data).hex()
        return oid

    def directory(name, oid, stamp):
        return dict(name=name, mode=0o40000, id=oid, mtime=stamp)

    def commit(repo, root, parent, desc, stamp, other=None):
        name, info = (leaf, "share") if repo == DOC else ("source", "files")
        obj = fixture.create.initial_commit(repo, root, name, info, stamp)
        obj.update(description=desc, parent_id=parent)
        if other:
            obj.update(second_parent_id=other, new_merge=1)
        head = obj["commit_id"] = v1.commit_id(json.dumps(obj).encode())
        added[key("commits", repo, head)] = json.dumps(obj).encode().hex()
        return head

    source = dict(name=change.src_names[0], mode=0o100644, modifier=v1.OWNER, id=file_id, size=size, mtime=5)
    keep = dict(source, name="keep", id=v1.ZERO, size=0)
    old_plain = directory("plain", tree(source, keep, old=True), 6)
    old_top = directory(top, tree(directory(leaf, v1.ZERO, 6), old=True), 6)
    s.views["origin"]["root"] = tree(old_plain, old_top, old=True)
    view = tree(dict(source, name=change.dst_names[0]))
    view_id = commit(DOC, view, OLD_DOC, f'Added "{change.dst_names[0]}"', 11)

    first_time, other_time = 14, (12 if fork else 16)
    sync_time, del_time = (first_time, other_time) if sync_first else (other_time, first_time)
    new_plain = directory("plain", tree(keep), del_time)
    new_top = directory(top, tree(directory(leaf, view, sync_time)), sync_time)
    delete = f'Deleted "{change.src_names[0]}"'
    first_root = tree(old_plain, new_top) if sync_first else tree(new_plain, old_top)
    first_id = commit(ORIGIN, first_root, PARENT, change.merge_desc if sync_first else delete, first_time)
    combined = tree(new_plain, new_top)
    last_desc = delete if sync_first else change.merge_desc
    other_id = None
    if fork:
        other_root = tree(new_plain, old_top) if sync_first else tree(old_plain, new_top)
        other_id = commit(ORIGIN, first_root if wrong_tree else other_root, first_id if wrong_parent else PARENT,
                          last_desc, other_time)
        last_desc = "Auto merge by system"
    last_id = commit(ORIGIN, first_root if tamper_merge else combined, first_id, last_desc, 17, other_id)
    s.receive(added)
    final = deepcopy(s.rows)
    for i, (head, stamp, n) in enumerate(((last_id, 17, 2), (view_id, 11, 1))):
        final["Branch"][i][3] = head
        final["RepoInfo"][i][3] = stamp
        final["RepoSize"][i][2:] = [size, head]
        final["RepoFileCount"][i][2] = n
    final["VirtualRepo"][0][4] = first_id if sync_first else last_id
    return s, final, other_id


class IncomingRaceTest(unittest.TestCase):
    def test_each_incoming_move_checks_both_orders_and_optional_second_parent(self):
        for change in (INTO, fixture.WRITES["after_c_handoff"][1]):
            for sync_first in (False, True):
                for fork in (False, True):
                    with self.subTest(name=change.name, sync_first=sync_first, fork=fork):
                        s, final, other_id = incoming_objects(change, sync_first, fork)
                        before = deepcopy(s.rows)
                        self.assertIsNone(s.pending(change, final))
                        self.assertEqual(s.pending(change, {**final, "VirtualRepo": before["VirtualRepo"]}),
                                         "doc.base_commit")
                        commits = s.apply(change, final, [10, 18 if sync_first else 14], 20)
                        view, first, last = commits
                        self.assertEqual([c["automatic"] for c in commits], [False, sync_first, not sync_first])
                        self.assertEqual((view["parent"], first["parent"], last["parent"]),
                                         (OLD_DOC, PARENT, first["head"]))
                        self.assertEqual(s.views["doc"]["base"], first["head"] if sync_first else last["head"])
                        self.assertEqual((s.rows, s.unchecked), (final, set()))
                        fixture.immediate(before, final, s, commits)
                        if fork:
                            other = last["second_parent"]
                            self.assertEqual((last["new_merge"], other["head"], other["parent"]), (1, other_id, PARENT))
                            self.assertEqual(other["automatic"], last["automatic"])
                            self.assertEqual(other["file_count"], 1 if sync_first else 3)
                            bad = deepcopy(final)
                            bad["RepoSize"][0][2:] = [other["size"], other_id]
                            bad["RepoFileCount"][0][2] = other["file_count"]
                            with self.assertRaisesRegex(ValueError, "统计"):
                                fixture.immediate(before, bad, s, commits)
                        else:
                            self.assertFalse({"new_merge", "second_parent"} & last.keys())

    def test_rejects_wrong_sibling_parent_or_branch_tree_or_merged_tree(self):
        for sync_first in (False, True):
            for fault in ("wrong_parent", "wrong_tree", "tamper_merge"):
                with self.subTest(sync_first=sync_first, fault=fault), self.assertRaises(ValueError):
                    s, final, _ = incoming_objects(INTO, sync_first, True, **{fault: True})
                    s.apply(INTO, final, [10, 18], 20)

    def test_wrong_base_merge_flag_missing_side_object_and_late_delete(self):
        for sync_first in (False, True):
            for fault in ("base", "flag", "missing", "time"):
                s, final, other = incoming_objects(INTO, sync_first, True)
                if fault == "base":
                    final["VirtualRepo"][0][4] = other
                    self.assertIsNone(s.pending(INTO, final))
                elif fault == "flag":
                    path = key("commits", ORIGIN, final["Branch"][0][3])
                    raw = json.loads(s.objects[path])
                    del raw["new_merge"]
                    s.objects[path] = json.dumps(raw).encode()
                elif fault == "missing":
                    s.unchecked.remove(key("commits", ORIGIN, other))
                with self.subTest(sync_first=sync_first, fault=fault), self.assertRaises(ValueError):
                    s.apply(INTO, final, [10, 13 if fault == "time" else 18], 20)

    def test_when_sync_publishes_first_deletion_is_immediate_but_base_may_lag(self):
        s, final, _ = incoming_objects(INTO, True, True)
        before = deepcopy(s.rows)
        commits = s.apply(INTO, final, [10, 17], 20)
        fixture.immediate(before, {**final, "VirtualRepo": before["VirtualRepo"]}, s, commits)
        premature = deepcopy(final)
        premature["Branch"][0][3] = commits[1]["head"]
        premature["RepoInfo"][0][3] = commits[1]["ctime"]
        premature["RepoSize"][0] = before["RepoSize"][0]
        with self.assertRaises(ValueError):
            fixture.immediate(before, premature, s, commits)

    def test_force_race_is_mysql_only(self):
        with self.assertRaisesRegex(ValueError, "MySQL"):
            fixture.run(None, "sqlite", force_race=True)


if __name__ == "__main__":
    unittest.main()
