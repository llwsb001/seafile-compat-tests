"""覆盖模板启动夹具的名称、顺序、对象、主键、事件与交接负对照。"""

from copy import deepcopy
import hashlib
from io import BytesIO
import json
from pathlib import Path
import tarfile
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch
import zlib

if __package__:
    from . import library_template_fixture as fixture, read_rpc_matrix as matrix
else:
    import library_template_fixture as fixture
    import read_rpc_matrix as matrix

model, rpc = fixture.model, fixture.rpc
RID = "00000000-0000-4000-8000-000000000001"
STAMP = 1700000000
API = SimpleNamespace(REVISION=fixture.share.REVISION, canonical=matrix.canonical,
                      digest=lambda value: matrix.sha(matrix.canonical(value)),
                      file_sha256=lambda path: hashlib.sha256(path.read_bytes()).hexdigest())


def history():
    h = model.History(RID)
    h.initial(STAMP)
    for name in model.VALID:
        h.append(name, [STAMP] * len(name.split("/")), STAMP, [STAMP, STAMP])
    return h


def export(root, h):
    storage = root / "seafile-data/storage"
    objects = {**h.objects, "commits/original/ab/cd": b"unchanged"}
    for key, body in objects.items():
        path = storage / key
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(zlib.compress(body) if key.startswith("fs/") else body)
    return storage


class TemplateTest(unittest.TestCase):
    def test_real_names_and_order_before_filtering_invalid_entries(self):
        archive = model.data.archive()
        self.assertEqual(hashlib.sha256(archive).hexdigest(), model.data.SHA256)
        names = []
        with tarfile.open(fileobj=BytesIO(archive), encoding="utf-8") as source:
            for entry in source:
                self.assertTrue(entry.name.startswith("library-template/") and ".." not in entry.name.split("/"))
                self.assertTrue(entry.isfile() or entry.isdir())
                name = entry.name.split("/", 1)[1].encode("utf-8", "surrogateescape")
                digest = hashlib.sha256(source.extractfile(entry).read()).hexdigest() if entry.isfile() else None
                names.append([name.hex(), digest])
        self.assertEqual(len(names), 9)
        self.assertEqual(model.order_of(names, True),
                         ["guide", "guide/Cafe\u0301", "guide/Cafe\u0301/re\u0301sume\u0301.txt",
                          "guide/empty", "empty.txt", "hello.txt"])
        observed = [names[5], *names[:5], *names[6:]]
        self.assertEqual(model.order_of(observed, True)[0], "hello.txt")
        normalized = [*names]
        normalized[1] = ["guide/Café".encode().hex(), None]
        for changed in (None, normalized, names[:-1], names + [names[-1]], [*names[1:], names[-1]],
                        [*names[:-1], [names[-1][0], "different"]]):
            with self.assertRaisesRegex(ValueError, "模板"):
                model.order_of(changed, True)
        with self.assertRaisesRegex(ValueError, "无模板"):
            model.order_of(names, False)

    def test_objects_preserve_nfd_empty_file_directory_and_payload(self):
        h = history()
        self.assertEqual((len(h.objects), len(h.commits), len(h.entries), h.size), (21, 7, 3, 33))
        self.assertEqual(h.head, "d614e279538edb6da683e79096251110e555678f")
        self.assertEqual(h.commits[-1]["root_id"], "ff0e421b37c0bf378c0db14cd73520b3d1b27cbb")
        self.assertEqual(h.tree[""]["empty.txt"]["id"], model.v1.ZERO)
        self.assertEqual(h.tree["guide"]["empty"]["mode"], 0o40000)
        self.assertEqual(h.tree["guide/Cafe\u0301"]["re\u0301sume\u0301.txt"]["modifier"], "System")
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            storage = export(root, h)
            actual = model.History(RID)
            actual.recover(root, h.head, list(model.VALID), [STAMP, STAMP])
            actual.verify(root)
            with self.assertRaisesRegex(ValueError, "遍历顺序"):
                model.History(RID).recover(root, h.head, sorted(model.VALID), [STAMP, STAMP])
            with self.assertRaisesRegex(ValueError, "窗口"):
                model.History(RID).recover(root, h.head, list(model.VALID), [STAMP + 1, STAMP + 1])
            # 父 ID、库名和说明不参与提交散列，单验哈希会漏报。
            path = storage / "commits" / RID / h.head[:2] / h.head[2:]
            for key in ("parent_id", "repo_name", "repo_desc"):
                path.write_bytes(json.dumps({**h.commits[-1], key: "wrong"}, ensure_ascii=False).encode())
                self.assertEqual(model.v1.commit_id(path.read_bytes()), h.head)
                with self.assertRaisesRegex(ValueError, "父链"):
                    actual.verify(root)
            export(root, h)
            block = next((storage / "blocks" / RID).glob("*/*"))
            block.write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "复算"):
                actual.verify(root)

    def test_absolute_event_order_and_real_commit_ids(self):
        obj = history().commits[1]
        message = json.dumps({"msg_type": "repo-update", "repo_id": RID, "commit_id": obj["commit_id"]})
        for content, stamp in ((message, STAMP), (message + " ", STAMP), (message, STAMP - 1),
                               (message.replace(obj["commit_id"], model.v1.ZERO), STAMP)):
            value = {"ret": {"content": content, "ctime": stamp}}
            call = {"text": rpc.first.compact(value), "typed": value, "window": [STAMP, STAMP], "request": rpc.POP}
            if (content, stamp) == (message, STAMP):
                self.assertEqual(rpc.event(API, [], "steps", "guide", call, obj, [STAMP, STAMP])["head"],
                                 obj["commit_id"])
            else:
                with self.assertRaises(ValueError):
                    rpc.event(API, [], "steps", "guide", call, obj, [STAMP, STAMP])


class PublicationTest(unittest.TestCase):
    def test_nullable_mapping_preserves_created_repo_and_unrelated_keys(self):
        h = history()
        for mysql in (False, True):
            for mapped in (False, True):
                rows = {k: [] for k in rpc.first.TABLES}
                rows["SystemInfo"] = [[1, "fixture_keep", "untouched"]]
                counters = dict.fromkeys(rows, 7) if mysql else {}
                h.publish(rows, counters, mapped=mapped)
                expected = [[1, "fixture_keep", "untouched"]]
                if mapped:
                    expected.append([7 if mysql else 2, model.KEY, h.repo])
                self.assertEqual(rows["SystemInfo"], expected)
                if mysql:
                    self.assertEqual(counters["SystemInfo"], 7 + int(mapped))
                self.assertEqual(rows["RepoOwner"][0][2], "System")
                self.assertEqual(rows["RepoInfo"][0][6], "system")
                self.assertEqual(rows["RepoSize"][0][2:], [33, h.head])
                self.assertEqual(rows["RepoFileCount"][0][2], 3)
                for table in ("SystemInfo", "RepoInfo", "RepoOwner", "Branch", "RepoFileCount", "RepoSize"):
                    wrong = deepcopy(rows)
                    wrong[table][0][0] += 1
                    with self.assertRaisesRegex(ValueError, table):
                        fixture.check_rows(wrong, rows, "steps")
                with self.assertRaisesRegex(ValueError, "复用"):
                    h.publish(rows, counters, mapped=mapped)

    def test_grant_is_scoped_even_if_start_fails(self):
        db = Mock()
        with fixture.grant_create(db, False):
            db._admin.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "启动失败"):
            with fixture.grant_create(db, True):
                raise RuntimeError("启动失败")
        grant, revoke = [c.args[0] for c in db._admin.call_args_list]
        self.assertEqual(grant.count(b"GRANT CREATE"), 2)
        self.assertEqual(revoke.count(b"REVOKE CREATE"), 2)
        db.query.side_effect = ["original", "extra permissions"]
        with self.assertRaisesRegex(ValueError, "恢复"):
            with fixture.grant_create(db, True):
                pass

    def test_wrong_aggregate_or_missing_mapping_times_out(self):
        rows = {k: [] for k in rpc.first.TABLES}
        h = history()
        h.publish(rows, {}, mapped=True)
        backend = Mock()
        backend.poll.return_value = rows
        self.assertEqual(fixture.wait_rows(None, None, backend, 1, 3, mapped=True), rows)
        for table in ("RepoFileCount", "RepoSize", "SystemInfo"):
            backend.poll.return_value = {**rows, table: []}
            with patch.object(fixture.time, "monotonic", side_effect=[0, 31]), self.assertRaises(TimeoutError):
                fixture.wait_rows(None, None, backend, 1, 3, mapped=True)
        with self.assertRaisesRegex(ValueError, "重复建库"):
            fixture.wait_rows(None, None, backend, 0, 3, mapped=True)


class ReplayTest(unittest.TestCase):
    def test_six_states_and_handoff_operations(self):
        lengths = {name: [len(fixture.steps(name, phase)) for phase in fixture.PHASES]
                   for name in fixture.PROFILES}
        self.assertEqual(lengths, {
            "valid": [6, 6, 9, 7], "missing": [18, 12, 15, 13], "dangling": [6, 6, 9, 7],
            "reject-mapping": [18, 18, 15, 13], "create-tables": [6, 6, 9, 7], "no-table": [6, 6, 10, 8],
        })
        for name, count in zip(fixture.PROFILES, (0, 1, 1, 2, 1, 4), strict=True):
            self.assertEqual(sum(fixture.creates(name, phase) for phase in fixture.PHASES), count)
            self.assertEqual([phase for phase in fixture.PHASES for _, request in fixture.steps(name, phase)
                              if request[0] == rpc.sql.POST], [fixture.HANDOFF])

    def test_candidate_never_starts_after_self_comparison_failure(self):
        candidate = Mock()
        runs = []

        def run_copy(api, seed, name, db, programs, factory):
            runs.append(factory)
            return {}

        with patch.object(fixture, "run_copy", side_effect=run_copy), \
                patch.object(fixture, "compare", side_effect=ValueError("自比不符")), \
                self.assertRaisesRegex(ValueError, "自比"):
            fixture.run(API, "sqlite", candidate)
        self.assertEqual(runs, [None] * (len(fixture.PROFILES) + 1))
        candidate.assert_not_called()


if __name__ == "__main__":
    unittest.main()
