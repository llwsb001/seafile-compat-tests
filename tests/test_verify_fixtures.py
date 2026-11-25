import json
import tempfile
import unittest
from pathlib import Path

from verify_fixtures import main, read_object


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
