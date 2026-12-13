"""仅测启动适配器的隔离、身份检查和回收，真实双库回放另行执行。"""

import hashlib
import json
from pathlib import Path
import runpy
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import read_server as adapter


class ServerTest(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "seafile-data/storage").mkdir(parents=True)
        (self.root / "seafile-data/seafile.db").touch()
        self.binary = self.root / "candidate"
        self.binary.write_bytes(b"candidate")
        self.identity = {
            "sha256": hashlib.sha256(b"candidate").hexdigest(), "pid": 12,
            "binary": adapter.BINARY, "client": adapter.BINDINGS,
        }

    @staticmethod
    def docker(*args, **kwargs):
        if args[0] == "image":
            return "image-1 " + adapter.C_REVISION
        if args[0] == "create":
            return "test-id"
        if args[0] == "inspect":
            return "143" if "ExitCode" in args[-2] else "none"
        return ""

    def test_mysql_requires_isolated_namespace(self):
        mysql_id = "b" * 64
        env = dict.fromkeys(adapter.MYSQL_KEYS, "fixture")
        env["EXTRA"] = "excluded"
        with self.assertRaises(ValueError):
            adapter.network_options(mysql_id, env)
        env["SEAFILE_MYSQL_DB_HOST"] = "127.0.0.1"
        with patch.object(adapter, "docker", return_value="true bridge"):
            with self.assertRaises(ValueError):
                adapter.network_options(mysql_id, env)
        with patch.object(adapter, "docker", return_value="true none"):
            network, values = adapter.network_options(mysql_id, env)
        self.assertEqual(network, "container:" + mysql_id)
        self.assertEqual(set(values), set(adapter.MYSQL_KEYS))

    def test_mismatched_binary_fails_and_only_collects_own_instance(self):
        server = adapter.ReadServer(self.root, self.binary, "image")
        with patch.object(adapter, "docker", side_effect=self.docker) as commands:
            with patch.object(server, "run", return_value={**self.identity, "sha256": "other"}):
                with self.assertRaisesRegex(ValueError, "产物"):
                    with server:
                        self.fail("不应进入已就绪状态")
            commands.assert_called_with("rm", "--force", "--volumes", "test-id")
            self.assertFalse(server.container_id)

    def test_stop_before_export_and_reject_nonempty_dest(self):
        server = adapter.ReadServer(self.root, self.binary, "image")
        with patch.object(adapter, "docker", side_effect=self.docker) as commands:
            with patch.object(server, "run", return_value=self.identity), server:
                with self.assertRaises(ValueError):
                    server.stop_and_export(self.root)
                dest = self.root / "export"
                dest.mkdir()
                server.stop_and_export(dest)
                self.assertTrue(server.stopped)
                with self.assertRaises(ValueError):
                    server.stop_and_export(dest)
            args = [call.args for call in commands.call_args_list]
        create = next(cmd for cmd in args if cmd[0] == "create")
        self.assertEqual(create[create.index("--network") + 1], "none")
        self.assertNotIn("-v", create)
        self.assertNotIn("-p", create)
        export = next(i for i, cmd in enumerate(args) if cmd[0] == "cp" and str(cmd[1]).startswith("test-id:"))
        self.assertLess(next(i for i, cmd in enumerate(args) if cmd[0] == "stop"), export)

    def test_web_profiles_use_exact_config_and_environment(self):
        for profile, host, port, enabled, suffix, override in (
            (None, "127.0.0.1", 8082, "false", "", None),
            ("http-alt", "127.0.0.1", 18082, "false", "", None),
            ("http-unix", "unix:/tmp/seaf/http.sock", 8082, "false", "", None),
            ("lifecycle", "127.0.0.1", 8082, "true", "", "false"),
            ("leading-zero-ttl", "127.0.0.1", 8082, "true", "web_token_expire_time=03\n", "false"),
            ("env-enabled", "127.0.0.1", 8082, "false", "", "true"),
            ("download-single", "127.0.0.1", 8082, "false", "worker_threads=1\n", None),
            ("sync-quota", "127.0.0.1", 8082, "false", "[quota]\ndefault=1K\n", None),
            ("sync-write", "127.0.0.1", 8082, "false", "verify_client_blocks_after_sync=true\n", None),
            ("zip-expiry", "127.0.0.1", 8082, "false", "web_token_expire_time=1\n", None),
            ("zip-size-limit", "127.0.0.1", 8082, "false", "max_download_dir_size=1\n", None),
            ("zip-windows-encoding", "127.0.0.1", 8082, "false", "[zip]\nwindows_encoding=GBK\n", None),
        ):
            server = adapter.ReadServer(self.root, self.binary, "image", web_profile=profile)
            with self.subTest(profile=profile), patch.object(adapter, "docker", side_effect=self.docker) as calls:
                with patch.object(server, "run", return_value=self.identity), server:
                    self.assertEqual(server.evidence["config"], (
                        f"[database]\ntype=sqlite\ncreate_tables=false\n[fileserver]\nhost={host}\n"
                        f"port={port}\nuse_go_fileserver={enabled}\n{suffix}"))
                create = next(c for c in calls.call_args_list if c.args[0] == "create")
                key = "ENABLE_GO_FILESERVER"
                self.assertEqual(server.web_env, {} if override is None else {key: override})
                self.assertEqual(create.args.count(key), int(override is not None))
                if override is not None:
                    self.assertEqual(create.kwargs["env"][key], override)

    def test_site_root_is_applied_to_the_running_service_only_for_fixed_profiles(self):
        for profile, root in ((None, "http://127.0.0.1:8082"), ("hub-root", "/"), ("hub-nested", "/seafile/")):
            server = adapter.ReadServer(self.root, self.binary, "image", web_profile=profile)
            with self.subTest(profile=profile), patch.object(adapter, "docker", side_effect=self.docker) as calls:
                with patch.object(server, "run", return_value=self.identity), server:
                    self.assertEqual(server.web_config, adapter.web_config(None)[0])
                create = next(c for c in calls.call_args_list if c.args[0] == "create")
                self.assertEqual(create.args.count("SITE_ROOT"), 1)
                self.assertEqual(create.kwargs["env"]["SITE_ROOT"], root)

    def test_web_profiles_reject_other_values_and_mixed_scenarios(self):
        for invalid in ("", False, 1, [], "internal", "lifecycle\nport=1",
                        "unix:/tmp/seaf/http.sock", "http-unix\nhost=unix:/tmp/other.sock"):
            with self.subTest(profile=invalid), self.assertRaisesRegex(ValueError, "Web"):
                adapter.ReadServer(self.root, self.binary, "image", web_profile=invalid)
        for profile in ("env-enabled", "http-unix", *adapter.WEB_SETTINGS, *adapter.SITE_ROOTS):
            for kwargs in ({"config_append": adapter.WEB_COPY}, {"create_tables": True}, {"template_tar": b""}):
                with self.subTest(profile=profile, options=kwargs), self.assertRaisesRegex(ValueError, "叠加"):
                    adapter.ReadServer(self.root, self.binary, "image", web_profile=profile, **kwargs)

    def test_config_only_accepts_frozen_v5_text_and_preserves_whitespace(self):
        path = Path(__file__).resolve().parents[2] / "fixtures/v5/config.json"
        text = json.loads(path.read_text(encoding="utf-8"))["profiles"]["sqlite-config"]["config_append"]
        for other in (text.strip(), text.replace("= 42 ", "= 42"), "[fileserver]\nport=9\n"):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "追加配置"):
                adapter.ReadServer(self.root, self.binary, "image", config_append=other)
        server = adapter.ReadServer(self.root, self.binary, "image", config_append=text)
        with patch.object(adapter, "docker", side_effect=self.docker), \
                patch.object(server, "run", return_value=self.identity), server:
            self.assertTrue(server.evidence["config"].endswith("\n" + text + "\n"))

    def test_only_exact_quota_appendices_are_allowed(self):
        path = Path(__file__).resolve().parents[2] / "fixtures/v5/quota.json"
        profiles = json.loads(path.read_text(encoding="utf-8"))["profiles"]
        allowed = [s["config_append"] for s in profiles.values() if "config_append" in s]
        self.assertEqual(len(allowed), 2)
        for text in allowed:
            server = adapter.ReadServer(self.root, self.binary, "image", config_append=text)
            with patch.object(adapter, "docker", side_effect=self.docker), \
                    patch.object(server, "run", return_value=self.identity), server:
                self.assertTrue(server.evidence["config"].endswith("\n" + text + "\n"))
            for other in (text.rstrip(), text + "default = 3m\n", text.replace("false", "true")):
                with self.assertRaisesRegex(ValueError, "追加配置"):
                    adapter.ReadServer(self.root, self.binary, "image", config_append=other)

    def test_history_accepts_only_the_frozen_head_only_config(self):
        path = Path(__file__).resolve().parents[2] / "fixtures/v8/history-retention.json"
        text = json.loads(path.read_text(encoding="utf-8"))["profiles"]["configured-default"]["config_append"]
        server = adapter.ReadServer(self.root, self.binary, "image", config_append=text)
        with patch.object(adapter, "docker", side_effect=self.docker), \
                patch.object(server, "run", return_value=self.identity), server:
            self.assertTrue(server.evidence["config"].endswith("\n" + text + "\n"))
        for other in (text + "\n", text.replace("0", "1"), text + "\n[database]\ntype=mysql"):
            with self.assertRaisesRegex(ValueError, "追加配置"):
                adapter.ReadServer(self.root, self.binary, "image", config_append=other)

    def test_only_fixed_cross_library_limits_are_accepted(self):
        text = "[web_copy]\nmax_files=3\nmax_size=1\n"
        server = adapter.ReadServer(self.root, self.binary, "image", config_append=text)
        with patch.object(adapter, "docker", side_effect=self.docker), \
                patch.object(server, "run", return_value=self.identity), server:
            self.assertTrue(server.evidence["config"].endswith("\n" + text + "\n"))
        for other in (text.strip(), text.replace("=3", "=4"), text + "[database]\ntype=mysql"):
            with self.subTest(other=other), self.assertRaisesRegex(ValueError, "追加配置"):
                adapter.ReadServer(self.root, self.binary, "image", config_append=other)

    def test_only_the_fixed_cloud_switch_is_accepted(self):
        server = adapter.ReadServer(self.root, self.binary, "image", config_append=adapter.CLOUD_CONFIG)
        with patch.object(adapter, "docker", side_effect=self.docker), \
                patch.object(server, "run", return_value=self.identity), server:
            self.assertIn("[general]\ncloud_mode=true\n", server.evidence["config"])
            self.assertIn("use_go_fileserver=false", server.evidence["config"])
        with self.assertRaisesRegex(ValueError, "追加配置"):
            adapter.ReadServer(self.root, self.binary, "image", config_append=adapter.CLOUD_CONFIG + "x=2")

    def test_fixed_template_and_boolean_create_tables_only(self):
        script = Path(__file__).resolve().parents[2] / "tests/library_template_data.py"
        template = runpy.run_path(str(script))["archive"]()
        for value in (1, None, "false"):
            with self.assertRaisesRegex(ValueError, "布尔值"):
                adapter.ReadServer(self.root, self.binary, "image", create_tables=value)
        for value in (bytearray(template), b"", template + b"x"):
            with self.assertRaisesRegex(ValueError, "模板归档"):
                adapter.ReadServer(self.root, self.binary, "image", template_tar=value)
        for options in ({}, {"create_tables": True, "template_tar": template}):
            server = adapter.ReadServer(self.root, self.binary, "image", **options)
            with patch.object(adapter, "docker", side_effect=self.docker) as commands, \
                    patch.object(server, "run", return_value=self.identity), server:
                setting = "true" if options else "false"
                self.assertIn(f"create_tables={setting}\n", server.evidence["config"])
            calls = commands.call_args_list
            copies = [c for c in calls if c.args[:2] == ("cp", "-")]
            self.assertEqual(len(copies), int(bool(options)))
            if options:
                self.assertEqual(copies[0].args[2], f"test-id:{adapter.DATA}")
                self.assertEqual(copies[0].kwargs, {"data": template})
                self.assertLess(calls.index(copies[0]), next(i for i, c in enumerate(calls) if c.args[0] == "start"))

    def test_missing_snapshot_fails_before_creation(self):
        missing = adapter.ReadServer(self.root / "missing", self.binary, "image")
        with patch.object(adapter, "docker") as commands, self.assertRaises(ValueError):
            with missing:
                self.fail("没有数据不应启动")
        commands.assert_not_called()


if __name__ == "__main__":
    unittest.main()
