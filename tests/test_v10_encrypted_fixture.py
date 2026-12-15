"""加密业务验收的负对照。"""

from copy import deepcopy
from hashlib import sha1, sha256
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch
from uuid import uuid4

if __package__:
    from . import v10_encrypted_fixture as fixture
else:
    import v10_encrypted_fixture as fixture

checks = fixture.checks
v1, data = checks.v1, checks.data


class Encryption(unittest.TestCase):
    def test_core_must_own_both_listeners_before_starting_consumers(self):
        identity = Mock()
        identity.listeners.return_value = False
        with patch.object(sys, "path", [str(fixture.HERE), *sys.path]), patch.dict(sys.modules, c_identity=identity):
            import v10_encrypted_probe as probe

            with patch.object(probe, "client_for") as connect, self.assertRaisesRegex(ValueError, "RPC"):
                probe.run(dict(pid=17, repo="test", phase="write"))
            identity.listeners.assert_called_once_with(Path("/proc/17"), "/tmp/seaf/seafile-data/seafile.sock", 8082)
            connect.assert_not_called()

    def test_core_identity_and_loopback_required_at_both_ends(self):
        process = dict(pid=17, binary="/tmp/seaf/seaf-server", sha256="a" * 64,
                       socket="/tmp/seaf/seafile-data/seafile.sock", container="one")
        expected = {k: v for k, v in process.items() if k != "container"}
        expected["http"] = dict(host="127.0.0.1", port=8082)
        result = dict(listeners=dict(before=expected, after=expected.copy()))
        fixture.check_listeners(process, result)
        for edge in ("before", "after"):
            for field, value in (("pid", 18), ("binary", "/opt/c/bin/seaf-server"), ("sha256", "b" * 64),
                                 ("socket", "/other.sock"), ("http", dict(host="0.0.0.0", port=8082)),
                                 ("http", dict(host="127.0.0.1", port=8083))):
                bad = deepcopy(result)
                bad["listeners"][edge][field] = value
                with self.subTest(edge=edge, field=field, value=value), self.assertRaises(ValueError):
                    fixture.check_listeners(process, bad)
            missing = deepcopy(result)
            del missing["listeners"][edge]
            with self.assertRaises(ValueError):
                fixture.check_listeners(process, missing)

    def test_rotation_rewraps_key_and_migration_preserves_it(self):
        first = dict(key="a" * 96, magic="b" * 64)
        changed = dict(key="c" * 96, magic="d" * 64)
        upgraded = dict(key=changed["key"], pwd_hash="e" * 64)
        checks.crypto(changed, first, 2)
        self.assertEqual(checks.crypto(upgraded, changed, 4)["pwd_hash_algo"], "pbkdf2_sha256")
        checks.crypto(upgraded, upgraded, 5)
        for obj, before, index in ((first, first, 2), (dict(changed, magic=first["magic"]), first, 2),
                                   (changed, first, 1), (dict(upgraded, key=first["key"]), changed, 4),
                                   (dict(upgraded, pwd_hash=first["magic"]), upgraded, 5)):
            with self.subTest(index=index), self.assertRaises(ValueError):
                checks.crypto(obj, before, index)

    def test_block_bytes_and_file_id(self):
        history = v1.History(str(uuid4()))
        name, block = "after-password.txt", b"A" * 48
        oid = sha1(block).hexdigest()
        obj = dict(type=1, version=1, size=len(data.FILES[name]), block_ids=[oid])
        info = dict(sha256=sha256(data.FILES[name]).hexdigest(), id=sha1(v1.fs_bytes(obj)).hexdigest(),
                    blocks=[dict(id=oid, sha256=sha256(block).hexdigest(), size=len(block))])
        checks.ciphertext(history, lambda *_: block, name, info)
        for raw, item in ((b"B" * 48, info), (block, dict(info, id=v1.ZERO)), (block, dict(info, blocks=[]))):
            with self.assertRaises(ValueError):
                checks.ciphertext(history, lambda *_: raw, name, item)

    def test_sync_record_matches_device_and_is_redacted(self):
        result = {"desktops": [{"device": actor, "issued": actor + "-id"} for actor in ("owner", "reader")],
                  "window": [1, 3]}
        rows = dict(RepoUserToken=[[i, "repo", data.OWNER, name + "-id"]
                                   for i, name in enumerate(("web", "owner", "reader"))],
                    RepoTokenPeerInfo=[[i, actor + "-id", actor, "127.0.0.1", actor, 2, None]
                                       for i, actor in enumerate(("owner", "reader"))])
        checks.check_sync(rows, view := deepcopy(result), "repo")
        self.assertTrue(all("issued" not in desk for desk in view["desktops"]))
        for table, index in (("RepoUserToken", 1), ("RepoUserToken", 2), ("RepoTokenPeerInfo", 1),
                             ("RepoTokenPeerInfo", 2), ("RepoTokenPeerInfo", 5)):
            bad = deepcopy(rows)
            bad[table][0][index] = 42
            with self.subTest(table=table, index=index), self.assertRaises(ValueError):
                checks.check_sync(bad, deepcopy(result), "repo")

    def test_metadata_only_commit_does_not_move_statistics(self):
        commits = [dict(commit_id=str(n), ctime=n) for n in range(5)]
        names = list(data.FILES)[:2]
        size = sum(len(data.FILES[k]) for k in names)
        rows = {table: [[1, "repo", *fields]] for table, fields in {
            "Repo": [], "RepoHead": ["master"], "RepoOwner": [data.OWNER], "Branch": ["master", "4"],
            "RepoInfo": [data.NAME, 4, 1, 1, data.OWNER, 0, None], "RepoSize": [size, "3"], "RepoFileCount": [2],
        }.items()}
        initial = ({table: [] for table in rows}, "original", {})
        stats = checks.check_database(initial, (rows, "original", {}), "repo", commits, names)
        self.assertEqual(stats["head"], "3")
        for table in ("RepoOwner", "Branch", "RepoSize", "RepoFileCount"):
            bad = deepcopy(rows)
            bad[table][0][-1] = "changed"
            with self.subTest(table=table), self.assertRaises(ValueError):
                checks.check_database(initial, (bad, "original", {}), "repo", commits, names)

    def test_reclone_only_allows_one_extra_negotiation_after_all_blocks(self):
        protocol = [4001, "GET", "protocol-version", 200]
        initial = [protocol] + [[4002, "GET", op, 200] for op in ("commit/HEAD", "download", "commit", "fs-id-list")]
        blocks = [[4003, "GET", "block", 200] for _ in range(3)]
        nine = initial + [[4004, "POST", "pack-fs", 200]] + blocks
        ten = nine + [protocol]
        checks.check_requests("reader", nine)
        checks.check_requests("reader", ten)
        invalid = {
            "missing_initial": nine[1:],
            "only_late": ten[1:],
            "early": nine[:-1] + [protocol] + nine[-1:],
            "too_many": ten + [protocol],
            "failed_initial": [[4010, "GET", "protocol-version", 500]] + nine[1:],
            "failed_final": nine + [[4010, "GET", "protocol-version", 500]],
            "changed_block_method": nine[:-1] + [[4011, "PUT", "block", 200]],
            "extra_block": ten + blocks[:1],
            "missing_block": nine[:-1] + [protocol],
            "failed_block": nine[:-1] + [[4012, "GET", "block", 403]],
            "pack_after_block": initial + nine[6:7] + nine[5:6] + nine[7:],
            "missing_head": ten[:1] + ten[2:],
            "extra_head": ten + ten[1:2],
        }
        for name, requests in invalid.items():
            with self.subTest(name=name), self.assertRaises(ValueError):
                checks.check_requests("reader", requests)

    def test_failed_request_counts_only_show_known_labels(self):
        rows = [[53002, "GET", "block", 200], [53001, "GET", "block", 200],
                [53003, "GET", "protocol-version", 403], [53004, "private-method", "block?private-value", 500]]
        with self.assertRaises(ValueError) as exc:
            checks.check_requests("reader", rows)
        message = str(exc.exception)
        self.assertIn("GET block 200 ×2", message)
        self.assertIn("GET protocol-version 403 ×1", message)
        self.assertNotIn("private", message)
        self.assertNotIn("5300", message)

    def test_real_upload_and_new_clone_are_required(self):
        req = [("GET", name) for name in ("protocol-version", "commit/HEAD", "download", "commit", "fs-id-list")]
        upload = req + [("GET", name) for name in ("protocol-version", "upload", "quota-check")]
        upload.append(("PUT", "commit"))
        upload += [("POST", name) for name in ("check-fs", "recv-fs", "check-blocks")]
        upload += [("PUT", name) for name in ("block", "block", "commit/HEAD")]
        download = req + [("POST", "pack-fs")] + [("GET", "block")] * 3
        result = dict(heads=[0, 1, 2, 3], desktops=[])
        for i, requests in enumerate((upload, download)):
            actor = ("owner", "reader")[i]
            result["desktops"].append(dict(
                pid=10 + i, port=18081 + i, sha256="bin", device=fixture.two.probe.device(actor),
                root="/tmp/two-clients/" + actor, before=3 if i else 0, after=3 if i else 1,
                files={name: sha256(content).hexdigest() for name, content in list(data.FILES.items())[:i + 1]},
                requests=[[4000, method, route, 200] for method, route in requests]))
        checks.check_desktops(result, "bin", fixture.two.probe.device)
        for i in range(2):
            bad = deepcopy(result)
            bad["desktops"][i]["requests"].pop()
            with self.assertRaises(ValueError):
                checks.check_desktops(bad, "bin", fixture.two.probe.device)
        result["desktops"][1]["files"].pop("sealed.txt")
        with self.assertRaises(ValueError):
            checks.check_desktops(result, "bin", fixture.two.probe.device)

    def test_comparison_rejects_reuse_and_missing_phases(self):
        copies = []
        for n in range(2):
            history = [dict(commit_id=f"{n}-{i}") for i in range(6)]
            files = {"a": dict(sha256="same", blocks=[dict(id=f"{n}-block-{i}") for i in range(4)])}
            phases = {name: dict(head=history[i]["commit_id"], files=files, records=[0, 0],
                                 permissions={"owner": "rw", "guest": 403}, codes={"create": 200})
                      for name, i in zip(("write", "migrate", "restart", "handoff", "verify"), (3, 4, 4, 5, 5))}
            processes = [dict(container=f"{n}-server-{i}", stats=dict(head=history[i]["commit_id"])) for i in range(4)]
            copies.append(dict(repo=str(uuid4()), backend="mysql", mysql_uuid=str(uuid4()), input_sha256="same",
                               fsck=dict(container=f"{n}-check", sha256="same"), history=history, phases=phases,
                               processes=processes))
        fixture.compare(copies)
        for field in ("repo", "mysql_uuid", "processes", "phases"):
            with self.subTest(field=field), self.assertRaises(ValueError):
                fixture.compare([copies[0], dict(copies[1], **{field: copies[0][field]})])
        copies[1]["phases"]["migrate"]["records"] = [1, 0]
        with self.assertRaises(ValueError):
            fixture.compare(copies)
        copies[1]["phases"].pop("migrate")
        with self.assertRaises(ValueError):
            fixture.compare(copies)


if __name__ == "__main__":
    unittest.main()
