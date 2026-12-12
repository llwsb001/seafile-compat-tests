"""独立验证方法清单、原客户端采集与脱敏，不需要 Docker 或真实数据。"""

from contextlib import redirect_stdout
import io
import json
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

if __package__:
    from . import read_rpc_matrix as rpc
else:
    import read_rpc_matrix as rpc


# 使用 C 的注册名。特别保留没有 seafile_ 前缀的方法。
METHODS = {
    "core": """
        seafile_get_repo seafile_count_repos seafile_get_repo_owner seafile_is_repo_owner
        seafile_server_repo_size seafile_get_commit seafile_list_dir_by_path seafile_get_file_id_by_path
        get_total_file_number get_total_storage seafile_branch_gets get_repo_status
        get_repo_history_limit get_system_default_repo_id
    """,
    "paths": """
        seafile_is_valid_filename seafile_list_dir seafile_list_file_blocks seafile_get_file_size
        seafile_get_dir_size seafile_get_dir_id_by_commit_and_path seafile_get_dir_id_by_path
        seafile_get_dirent_by_path seafile_check_repo_blocks_missing get_file_count_info_by_path
        search_files search_files_by_path seafile_get_file_id_by_commit_and_path
    """,
    "lists": """
        seafile_get_repos_by_id_prefix seafile_get_repo_list seafile_get_orphan_repo_list
        seafile_list_owned_repos seafile_search_repos_by_name seafile_repo_query_access_property
        get_trash_repo_owner convert_repo_path get_virtual_repos_by_owner get_virtual_repo
        get_trash_repo_list get_trash_repos_by_owner
    """,
    "history": """
        seafile_diff seafile_list_file_revisions seafile_calc_files_last_modified get_deleted
        seafile_get_commit_list
    """,
}


def sample():
    entries = {
        "/docs": {"id": "docs-id"},
        rpc.BIG: {"id": "big-id", "blocks": [{"id": "block-id"}] * 5},
        rpc.EMPTY: {"id": rpc.ZERO},
    }
    return {
        "pid": 42,
        "owner": "owner@example.test",
        "repos": {
            "plain": {"repo_id": "plain-repo-id", "head": "p1", "root": "root", "entries": entries},
            "virtual": {"repo_id": "v", "head": "v1", "root": "docs-id", "store_id": "plain-repo-id"},
            "encrypted": {"repo_id": "e", "head": "e1", "entries": {"/secret/secret.txt": {"id": "secret"}}},
        },
    }


class MatrixTest(unittest.TestCase):
    def test_all_groups_and_original_signatures(self):
        selected = rpc.select(sample())
        self.assertEqual(list(selected), list(METHODS))
        self.assertEqual([len(group) for group in selected.values()], [67, 124, 48, 30])
        for group, expected in METHODS.items():
            self.assertEqual({case[0] for case in selected[group]}, set(expected.split()))
        for method, arities in (("seafile_diff", {3, 4}), ("seafile_calc_files_last_modified", {2, 3})):
            self.assertEqual({len(case) - 1 for case in selected["history"] if case[0] == method}, arities)

    def test_partial_groups_and_bad_inputs(self):
        groups = ["history", "core"]
        self.assertEqual(list(rpc.select({**sample(), "groups": groups})), groups)
        for invalid in ([], "core", ["paths", "paths"], ["unknown"], [None]):
            with self.assertRaises(rpc.MatrixError):
                rpc.select({**sample(), "groups": invalid})
        with self.assertRaises(rpc.MatrixError):
            rpc.select({**sample(), "pid": True})
        with self.assertRaises(rpc.MatrixError):
            rpc.select({**sample(), "owner": ""})

    def test_object_decoding_and_empty_lists(self):
        obj = {"commit-id": "abc"}
        self.assertEqual(rpc.expected_decoded("seafile_get_commit", {"ret": obj}),
                         {"ret": {"commit_id": "abc"}})
        self.assertEqual(rpc.expected_decoded("seafile_branch_gets", {"ret": [obj]}),
                         {"ret": [{"commit_id": "abc"}]})
        self.assertEqual(rpc.expected_decoded("seafile_branch_gets", {"ret": None}), {"ret": []})
        self.assertEqual(rpc.expected_decoded("seafile_get_commit", {"ret": None}), {"ret": None})

    def test_full_hashes_preserve_raw_format_without_exposing_data(self):
        request = ("seafile_get_repo_owner", "private-id")
        value = {"ret": "private-owner"}
        hashes = []
        for text in (json.dumps(value), rpc.canonical(value)):
            client = SimpleNamespace(peer=42, calls=2, read=lambda _: (text, value))
            report = rpc.collect({"core": [request]}, client)
            self.assertNotIn("private", json.dumps(report))
            hashes.append(report["cases"][0])
        self.assertNotEqual(hashes[0]["raw_sha256"], hashes[1]["raw_sha256"])
        self.assertEqual(hashes[0]["json_sha256"], hashes[1]["json_sha256"])
        self.assertEqual(hashes[0]["decoded_sha256"], hashes[1]["decoded_sha256"])

    def test_errors_require_client_decoding_and_valid_envelope(self):
        request = {"core": [("seafile_get_repo", "invalid")]}
        response = {"err_code": 503, "err_msg": "private", "ret": None}
        client = SimpleNamespace(peer=42, calls=2, read=lambda _: (json.dumps(response), {"error": "private"}))
        report = rpc.collect(request, client)
        self.assertEqual(report["groups"]["core"]["errors"], 1)
        self.assertNotIn("private", json.dumps(report))
        for value in (response, {"ret": -1}, {"err_code": 500, "err_msg": "unregistered"}):
            client.read = lambda _: (json.dumps(value), {"ret": False})
            with self.assertRaises(rpc.MatrixError):
                rpc.collect(request, client)

    @patch.object(rpc.socket, "SO_PEERCRED", 17, create=True)
    def test_wrong_peer_and_reconnect_are_rejected(self):
        class Stub:
            service_name = rpc.SERVICE

            def __init__(self, _path):
                pass

            def _create_transport(self):
                pipe = SimpleNamespace(settimeout=lambda _: None, getsockopt=lambda *_: struct.pack("=3i", 42, 1, 1))
                return SimpleNamespace(pipe=pipe)

        modules = {
            "pysearpc": SimpleNamespace(SearpcError=RuntimeError),
            "pysearpc.client": SimpleNamespace(SearpcObjEncoder=json.JSONEncoder),
            "seafile": SimpleNamespace(ServerThreadedRpcClient=Stub, rpcclient=SimpleNamespace(__file__=rpc.CLIENT)),
        }
        with patch.dict(sys.modules, modules), patch.dict(rpc.os.environ, SEAFILE_DATA_DIR="/tmp/fixture"):
            with self.assertRaisesRegex(rpc.MatrixError, "实际进程"):
                rpc.client_for(41)._create_transport()
            client = rpc.client_for(42)
            client._create_transport()
            with self.assertRaisesRegex(rpc.MatrixError, "复用"):
                client._create_transport()

    def test_failure_never_prints_partial_results_or_exception_payload(self):
        payload = {**sample(), "groups": ["core"]}
        output = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(json.dumps(payload))), redirect_stdout(output):
            with patch.object(rpc, "client_for", side_effect=OSError("private")):
                with self.assertRaises(SystemExit) as failed:
                    rpc.main()
        self.assertEqual(output.getvalue(), "")
        self.assertNotIn("private", str(failed.exception))


if __name__ == "__main__":
    unittest.main()
