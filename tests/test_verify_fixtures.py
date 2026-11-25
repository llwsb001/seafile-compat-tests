import json
import shutil
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from verify_fixtures import main, read_object, verify_database
from verify_go_read_path import main as verify_go_read_path


class VerifyFixturesTest(unittest.TestCase):
    def setUp(self):
        workdir = tempfile.TemporaryDirectory()
        self.addCleanup(workdir.cleanup)
        self.fixtures = Path(workdir.name)
        manifest = {"counts": {"blocks": 1, "fs": 0, "commits": 0}}
        (self.fixtures / "manifest.json").write_text(json.dumps(manifest))
        (self.fixtures / "storage.tar.sha256").write_text("0" * 64)
        self.inventory = self.fixtures / "expected" / "objects.jsonl"
        self.inventory.parent.mkdir()
        self.inventory.write_text('{"type":"blocks"}\n')

    def test_missing_storage_archive_fails(self):
        with self.assertRaisesRegex(FileNotFoundError, "storage.tar"):
            main(self.fixtures)

    def test_wrong_archive_digest_fails(self):
        (self.fixtures / "storage.tar").write_bytes(b"different archive")
        with self.assertRaisesRegex(ValueError, "SHA-256"):
            main(self.fixtures)

    def test_empty_inventory_fails(self):
        self.inventory.write_text("")
        with self.assertRaisesRegex(ValueError, "对象数量"):
            main(self.fixtures)

    def test_block_starting_with_zlib_magic_is_raw(self):
        path = self.fixtures / "block"
        data = b"xraw content"
        path.write_bytes(data)
        self.assertEqual(read_object(path, "blocks"), (data, len(data)))

    def test_go_read_path_rejects_changed_database(self):
        (self.fixtures / "manifest.json").write_text(json.dumps({"seafile_db_sha256": "0" * 64}))
        db_path = self.fixtures / "db" / "seafile.db"
        db_path.parent.mkdir()
        db_path.write_bytes(b"different database")

        with patch.object(sys, "argv", ["verify_go_read_path.py", str(self.fixtures), "."]):
            with self.assertRaisesRegex(ValueError, "seafile.db SHA-256"):
                verify_go_read_path()

    def test_changed_plain_repo_head_fails_database_verification(self):
        frozen = Path(__file__).resolve().parents[1] / "fixtures" / "v1"
        manifest = json.loads((frozen / "manifest.json").read_text(encoding="utf-8"))
        db_path = self.fixtures / "seafile.db"
        shutil.copyfile(frozen / "db" / "seafile.db", db_path)
        verify_database(db_path, manifest["seafile_db_sha256"])

        repo_id = manifest["repos"]["plain"]
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute(
                "UPDATE Branch SET commit_id = ? WHERE repo_id = ? AND name = 'master'",
                ("0" * 40, repo_id),
            )

        with self.assertRaisesRegex(ValueError, "seafile.db SHA-256"):
            verify_database(db_path, manifest["seafile_db_sha256"])
