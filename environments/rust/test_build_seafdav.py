"""SeafDAV 镜像只能使用指定原版、消费者、依赖锁与导出的提交。"""

import hashlib
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from . import build_seafdav as build
else:
    import build_seafdav as build


class SeafDAVBuild(unittest.TestCase):
    def test_image_and_parents(self):
        labels = {"org.seafile.test." + key: value for key, value in (
            ("seafdav", build.DAV), ("seafobj", build.OBJ), ("dav-lock", build.LOCK),
            ("seahub", build.hub.HUB), ("requirements", build.hub.LOCK), ("hub-image", "hub-id"),
        )}
        with patch.object(build.hub, "checked_image", return_value="hub-id"), \
                patch.object(build.hub, "inspect", return_value=("dav-id", labels)) as inspect:
            self.assertEqual(build.checked_image(), "dav-id")
            inspect.assert_called_once_with(build.IMAGE)
            for key in tuple(labels):
                with self.subTest(key=key), patch.dict(labels, {key: "other"}), self.assertRaises(ValueError):
                    build.checked_image()

    def test_source_export_ignores_local_worktree(self):
        with TemporaryDirectory() as tmp, patch.object(build.subprocess, "run") as run:
            root = Path(tmp)
            context = root / "build"
            context.mkdir()
            source = root / "source"
            build.prepare(context, source)
            self.assertEqual(hashlib.sha256((context / "dav.lock").read_bytes()).hexdigest(), build.LOCK)
            self.assertEqual(run.call_count, 4)
            for index, (name, revision) in enumerate((("seafdav", build.DAV), ("seafobj", build.OBJ))):
                archive = root / (name + ".tar")
                args, extract = run.call_args_list[2 * index:2 * index + 2]
                self.assertEqual(args.args[0], ["git", "-C", source / name, "--no-replace-objects", "archive",
                                                "--format=tar", "--output", archive, "--prefix=" + name + "/", revision])
                self.assertEqual(extract.args[0], ["tar", "-xf", archive, "-C", context])

    def test_modified_lock_prevents_fetch(self):
        with TemporaryDirectory() as tmp, patch.object(build, "LOCK", "0" * 64), \
                patch.object(build.subprocess, "run") as run:
            with self.assertRaises(ValueError):
                build.prepare(Path(tmp))
            run.assert_not_called()
