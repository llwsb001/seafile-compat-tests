"""固定空值、未注册方法、故障回退和测试实例身份的判定边界。"""

from contextlib import closing, nullcontext
from copy import deepcopy
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

if __package__:
    from . import read_boundary_fixture as fixture, read_boundary_probe as probe
else:
    import read_boundary_fixture as fixture
    import read_boundary_probe as probe

IDS = {name: str(UUID(int=i)) for i, name in enumerate(("plain", "encrypted", "virtual", "trash"), 1)}


class ReadBoundaryTest(unittest.TestCase):
    def test_fixed_boundary_requests(self):
        batches = fixture.batches(IDS)
        steps = [row for batch in batches.values() for row in batch]
        self.assertEqual(len(steps), 17)
        self.assertEqual(len({row[0] for row in steps}), len(steps))
        self.assertEqual(len(fixture.controls(IDS)), 13)
        self.assertEqual({k for k, _, r in steps if r.get("err_code") == 503},
                         {"trash-null-id", "filename-null-id", "filename-null-name", "filename-both-null",
                          "virtual-invalid-id"})
        self.assertEqual({k for k, _, r in steps if r.get("err_code") == 500},
                         {"count", "files", "storage", "trash-list"})
        self.assertEqual({k for k, _, r in steps if r == {"ret": None}},
                         {"virtual-missing", "all", "orphan", "search", "default-id", "trash-owner",
                          "owned", "virtual"})
        self.assertEqual(batches["VirtualRepo"][0][1], batches["invalid-mapping"][0][1])
        self.assertEqual({tuple(request) for _, request, _ in batches["arguments"]}, {
            ("get_trash_repo_owner", None), ("seafile_is_valid_filename", None, "ok.txt"),
            ("seafile_is_valid_filename", IDS["plain"], None), ("seafile_is_valid_filename", None, None),
            ("get_virtual_repo", IDS["plain"], "/no-such-path", None),
        })

    def test_null_list_must_be_registered_and_decoded(self):
        def check(text, typed):
            client = SimpleNamespace(read=lambda _: (text, typed))
            return probe.read(client, "orphan", ["seafile_get_orphan_repo_list"], {"ret": None})

        normal = check('{"ret":null}', {"ret": []})[1]
        spaced = check('{"ret": null}', {"ret": []})[1]
        self.assertNotEqual(normal["raw"], spaced["raw"])
        self.assertEqual(normal["json"], spaced["json"])
        for text, decoded in (
            ('{"err_code":501,"err_msg":"not registered"}', {"error": "not registered"}),
            ('{"ret":null,"err_code":500,"err_msg":"failed"}', {"error": "failed"}),
            ('{"ret":[]}', {"ret": []}), ('{"ret":null}', {"ret": None}),
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                check(text, decoded)

    def test_fault_always_restores_table_and_mapping(self):
        with closing(sqlite3.connect(":memory:", isolation_level=None)) as db:
            db.execute("CREATE TABLE VirtualRepo (repo_id TEXT PRIMARY KEY)")
            db.execute("INSERT INTO VirtualRepo VALUES (?)", (IDS["virtual"],))
            select = "SELECT repo_id FROM VirtualRepo"
            for name in ("VirtualRepo", "invalid-mapping"):
                with self.subTest(name=name), self.assertRaisesRegex(RuntimeError, "interrupted"):
                    with fixture.fault(db.execute, name, IDS):
                        if name == "VirtualRepo":
                            with self.assertRaises(sqlite3.OperationalError):
                                db.execute(select)
                        else:
                            self.assertEqual(db.execute(select).fetchone(), ("x" * 36,))
                        raise RuntimeError("interrupted")
                self.assertEqual(db.execute(select).fetchone(), (IDS["virtual"],))
            with self.assertRaises(ValueError), fixture.fault(db.execute, "Unknown", IDS):
                self.fail("接受了清单外的表")

    def test_database_digest_detects_row_and_schema_changes(self):
        api = SimpleNamespace(digest=probe.rpc.canonical)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for i in range(5):
                with closing(sqlite3.connect(root / f"{i}.db")) as db:
                    db.execute("CREATE TABLE Repo (id INTEGER PRIMARY KEY)")
            with closing(sqlite3.connect(root / "0.db", isolation_level=None)) as db:
                initial = fixture.database_digest(api, root, None)
                with fixture.fault(db.execute, "Repo", IDS):
                    self.assertNotEqual(fixture.database_digest(api, root, None), initial)
                self.assertEqual(fixture.database_digest(api, root, None), initial)
                db.execute("INSERT INTO Repo VALUES (1)")
                self.assertNotEqual(fixture.database_digest(api, root, None), initial)

    def test_followup_uses_same_client_and_must_succeed(self):
        calls = []
        client = SimpleNamespace(peer=42, calls=0)

        def read(request):
            calls.append(request)
            client.calls += 2
            if len(calls) == 1:
                return '{"ret":null}', {"ret": None}
            return '{"ret":0}', {"ret": 0}

        client.read = read
        with patch.object(probe.rpc, "client_for", return_value=client) as factory:
            with self.assertRaisesRegex(ValueError, "followup"):
                probe.run({"pid": 42, "backend": "mysql", "phase": "VirtualRepo", "ids": IDS})
        factory.assert_called_once_with(42)
        self.assertEqual(calls, [["get_virtual_repo", IDS["plain"], "/docs", None],
                                 ["seafile_is_valid_filename", IDS["plain"], "ok.txt"]])

    def test_compare_rejects_reused_instance_or_mismatched_evidence(self):
        api = SimpleNamespace(digest=probe.rpc.canonical)
        seed = {"container": "seed", "backend": "mysql"}

        def result(key):
            return {"processes": [{"container": key}, {"container": key + "-c"}], "mysql_uuid": key,
                    "input_sha256": "snapshot", "cases": [{"name": "count", "raw": "r", "decoded": "d"}],
                    "controls": [{"name": "library", "raw": "ok"}]}

        first, second = result("first"), result("second")
        fixture.compare(api, [first, second], seed)
        for field in ("processes", "mysql_uuid", "input_sha256", "cases", "controls"):
            bad = deepcopy(second)
            if field in ("cases", "controls"):
                bad[field][0]["raw"] = "changed"
            elif field == "input_sha256":
                bad[field] = "other"
            else:
                bad[field] = first[field]
            with self.subTest(field=field), self.assertRaises(ValueError):
                fixture.compare(api, [first, bad], seed)

    def test_original_c_cannot_impersonate_candidate(self):
        seed = {"image": "i", "config": "c", "backend": "sqlite", "client": fixture.CLIENT, "sha256": "original"}

        def original(root, db):
            return nullcontext(SimpleNamespace(evidence=seed))

        api = SimpleNamespace(inventory=lambda *args: {}, storage_manifest=lambda _: {}, CServer=original)
        with TemporaryDirectory() as tmp, patch.object(fixture, "database_digest", return_value="digest"):
            with self.assertRaisesRegex(ValueError, "服务端身份"):
                fixture.run_copy(api, Path(tmp), IDS, None, seed, original)


if __name__ == "__main__":
    unittest.main()
