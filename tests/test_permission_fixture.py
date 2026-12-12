"""权限回放的冻结边界、撤销快照、原版角色与 MySQL 造数。"""

from contextlib import nullcontext
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import permission_fixture as fixture
    from . import permission_data as data
else:
    import permission_fixture as fixture
    import permission_data as data


class PermissionFixtureTest(unittest.TestCase):
    def test_cases_and_frozen_names(self):
        methods = set()
        for name, size, frozen in (("permissions", 51, 21), ("cloud", 7, 4), ("revoked", 6, 4)):
            steps = fixture.cases(name)
            self.assertEqual(size, len(steps))
            self.assertEqual(size, len({s["name"] for s in steps}))
            self.assertEqual(frozen, sum("raw" in s for s in steps))
            methods.update(s["request"][0] for s in steps)
        self.assertEqual(methods, {"check_permission", "check_permission_by_path", "list_dir_with_perm"})
        with self.assertRaises(ValueError):
            fixture.cases("other")

    def test_only_verified_assets_enter_new_empty_roots(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaises(ValueError):
                data.restore_files(root, "unknown")
            with patch.object(data, "MANIFEST", "0" * 64), self.assertRaisesRegex(ValueError, "清单"):
                data.restore_files(root, "granted")
            data.restore_files(root, "granted")
            with self.assertRaises(ValueError):
                data.restore_files(root, "revoked")
            self.assertTrue(all((root / path).is_file() for path in data.PATHS.values()))
            self.assertTrue((root / "seafile-data/storage/fs").is_dir())

    def test_both_sqlite_snapshots_seed_corresponding_mysql_rows(self):
        for snapshot, memberships, personal in (("granted", 5, 6), ("revoked", 4, 5)):
            with self.subTest(snapshot=snapshot), TemporaryDirectory() as tmp:
                root = Path(tmp)
                data.restore_files(root, snapshot)
                sql, counts = data.mysql_data(root)
                self.assertEqual(len(counts), 18)
                self.assertEqual(counts["Repo"], 12)
                self.assertEqual(counts["GroupUser"], memberships)
                self.assertEqual(counts["SharedRepo"], personal)
                self.assertEqual(counts["RepoGroup"], 6)
                self.assertNotIn("example.test", sql)
                self.assertIn("USE ccnet_db;", sql)
                self.assertIn("USE seafile_db;", sql)
                self.assertNotIn("CREATE TABLE", sql)

    def test_mysql_literals_preserve_content(self):
        value = "汉字'\\"
        self.assertEqual(data.sql_value(value), "_utf8mb4 X'" + value.encode().hex() + "'")
        self.assertEqual(data.sql_value(-3), "-3")
        self.assertEqual(data.sql_value(None), "NULL")
        with self.assertRaises(ValueError):
            data.sql_value(3.5)

    def test_cannot_pass_original_as_candidate(self):
        expected = {"backend": "sqlite", "image": "test", "client": "client",
                    "config": "use_go_fileserver=false\n", "sha256": "c"}

        def original(root, db, *, config_append):
            return nullcontext(SimpleNamespace(evidence=expected))

        with patch.object(fixture.data, "storage", return_value={}), \
                patch.object(fixture.data, "database", return_value="db"):
            with self.assertRaisesRegex(ValueError, "服务端身份"):
                fixture.run_profile(None, "sqlite", None, None, "permissions", expected, original)
            with self.assertRaisesRegex(ValueError, "配置"):
                fixture.run_profile(None, "sqlite", None, None, "cloud", expected, original)


if __name__ == "__main__":
    unittest.main()
