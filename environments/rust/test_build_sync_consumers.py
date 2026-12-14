"""构建不得从工作目录、其它客户端版本或不符的工具链取用输入。"""

from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from . import build_sync_consumers as build
else:
    import build_sync_consumers as build


class Sources(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.context = self.root / "build"
        self.context.mkdir()

    def test_exports_exact_git_trees_even_with_local_checkout(self):
        with patch.object(build, "output", side_effect=[build.CLIENT_TREE, build.NOTIFY_TREE]) as output, \
                patch.object(build.subprocess, "run") as run:
            build.sources(self.context, self.root, self.root / "client")
        for index, (repo, revision) in enumerate((
            (self.root / "client", build.CLIENT + "^{tree}"),
            (self.root / "repos/seafile-server", build.hub.C + ":notification-server"),
        )):
            git = ("git", "-C", repo, "--no-replace-objects")
            self.assertEqual(output.call_args_list[index].args, (*git, "rev-parse", revision))
            command = run.call_args_list[index * 2].args[0]
            self.assertEqual(command[:6], [*git, "archive", "--format=tar"])
            self.assertEqual(command[-1], revision)

    def test_modified_client_lock_or_mismatched_git_tree_stops_before_export(self):
        with patch.object(build.subprocess, "run") as run:
            with patch.object(build, "CLIENT", "a" * 40), self.assertRaises(ValueError):
                build.sources(self.context, self.root, None)
            with patch.object(build, "output", return_value="b" * 40), self.assertRaises(ValueError):
                build.sources(self.context, self.root, self.root)
            run.assert_not_called()

    def test_module_bytes_and_toolchain_are_checked_before_compilation(self):
        inputs = {"go.mod": sha256(b"module").hexdigest(), "go.sum": sha256(b"sums").hexdigest()}
        with patch.object(build, "INPUTS", inputs), patch.object(build.subprocess, "run") as run, \
                patch.object(build, "output", return_value="wrong") as output:
            (self.root / "go.mod").write_bytes(b"module")
            (self.root / "go.sum").write_bytes(b"different")
            with self.assertRaises(ValueError):
                build.build_notification(self.root, self.context, "arm64")
            output.assert_not_called()
            (self.root / "go.sum").write_bytes(b"sums")
            with self.assertRaisesRegex(ValueError, build.GO):
                build.build_notification(self.root, self.context, "arm64")
            run.assert_not_called()

    def test_image_must_bind_hub_revision_consumers_and_actual_notification_binary(self):
        labels = {"org.seafile.test." + key: value for key, value in (
            ("desktop", build.CLIENT), ("hub-image", "hub"), ("go", build.GO), ("notify", "a" * 64),
            ("seahub", build.hub.HUB), ("requirements", build.hub.LOCK),
        )}
        with patch.object(build.hub, "checked_image", return_value="hub"), \
                patch.object(build.hub, "inspect", return_value=("image", labels)), \
                patch.object(build, "artifacts", return_value={"notification_sha256": "a" * 64}):
            self.assertEqual(build.checked_image(), "image")
            for key in labels:
                with self.subTest(key=key), patch.dict(labels, {key: "other"}), self.assertRaises(ValueError):
                    build.checked_image()
