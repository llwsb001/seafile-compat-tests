"""不启动容器，检查比较器能识别补写偏差和无关改动。"""

from contextlib import closing
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock

if __package__:
    from . import owned_repo_fixture as fixture
else:
    import owned_repo_fixture as fixture


class OwnedRepoFixtureTest(unittest.TestCase):
    def test_only_two_rows_may_change(self):
        ids = {"cache": "a", "nullmod": "b"}
        before = {"b": ["B", 20, 1, 0, None, 1, "wiki"], "c": ["C", 30, 1, 1, "C", 0, None]}
        expected = {**before, "a": ["A", 10, 1, 0, "A", 0, None], "b": ["B", 20, 1, 0, "B", 1, "wiki"]}
        fixture.check_rows(ids, before, expected, expected)
        for changed in (before, {**before, "a": expected["a"]}, {**expected, "c": expected["a"]},
                        {**expected, "b": [*expected["b"][:5], 0, None]}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                fixture.check_rows(ids, before, changed, expected)

    def test_invalid_sample_ids_stop_before_sql(self):
        db = Mock()
        for bad in ("", "no-id", "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                fixture.prepare_extra(None, db, {"cache": bad})
        db.query.assert_not_called()

    def test_sensitive_to_other_database(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            with closing(sqlite3.connect(root / "other.db")) as other, \
                    closing(sqlite3.connect(root / "seafile.db")) as repo:
                repo.executescript("CREATE TABLE RepoInfo (repo_id TEXT); INSERT INTO RepoInfo VALUES ('A');")
                other.executescript("CREATE TABLE GroupUser (name TEXT); INSERT INTO GroupUser VALUES ('B');")
                start = fixture.other_data(root, None)
                repo.executescript("INSERT INTO RepoInfo VALUES ('C');")
                self.assertEqual(start, fixture.other_data(root, None))
                other.executescript("UPDATE GroupUser SET name='D';")
                self.assertNotEqual(start, fixture.other_data(root, None))

    def test_mysql_excludes_only_repo_info(self):
        db = Mock()
        db.snapshot.side_effect = [b"INSERT INTO `RepoInfo` VALUES (1);\nINSERT INTO `Branch` VALUES (2);",
                                   b"INSERT INTO `RepoInfo` VALUES (3);\nINSERT INTO `Branch` VALUES (2);",
                                   b"INSERT INTO `RepoInfo` VALUES (3);\nINSERT INTO `Branch` VALUES (4);"]
        start = fixture.other_data(None, db)
        self.assertEqual(start, fixture.other_data(None, db))
        self.assertNotEqual(start, fixture.other_data(None, db))


if __name__ == "__main__":
    unittest.main()
