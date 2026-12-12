"""固定一个竞争顺序验证双亲、冲突名、输入和候选执行顺序。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import zlib

if __package__:
    from . import empty_paths_concurrent as race
else:
    import empty_paths_concurrent as race

REPO = "00000000-0000-4000-8000-000000000001"
BASE = "f" * 40


def scenario():
    requests, commits = [], {}
    for (method, name), author in zip(race.ROUNDS[0][1:], race.AUTHORS, strict=True):
        requests.append([method, REPO, "/docs", name, author])
        desc = f'Added "{name}"' if name == "beta" else f'Added directory "{name}"'
        data = {"repo_id": REPO, "root_id": "b" * 40, "creator": race.v1.ZERO, "creator_name": author,
                "description": desc, "ctime": 1700000001, "parent_id": BASE, "second_parent_id": None}
        data["commit_id"] = race.v1.commit_id(json.dumps(data).encode())
        commits[data["commit_id"]] = data
    first, second = commits
    merge = dict(data, new_merge=1, parent_id=first, second_parent_id=second, description="Auto merge by system")
    merge["commit_id"] = race.v1.commit_id(json.dumps(merge).encode())
    commits[merge["commit_id"]] = merge
    return requests, commits


class ConcurrentPathsTest(unittest.TestCase):
    def test_exports_must_preserve_second_parent_bytes_and_its_own_tree(self):
        _, commits = scenario()
        with TemporaryDirectory() as tmp:
            root = Path(tmp)

            def put(kind, oid, data):
                path = root / "seafile-data/storage" / kind / REPO / oid[:2] / oid[2:]
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
                return path

            expected = {}
            for index, commit in enumerate(commits.values()):
                fs = race.v1.fs_bytes({"type": 3, "version": 1, "dirents": [
                    {"name": str(index), "id": race.v1.ZERO}]})
                commit["root_id"] = race.v1.sha1(fs)
                tree = put("fs", commit["root_id"], zlib.compress(fs))
                if index == 2:
                    commit["parent_id"], commit["second_parent_id"] = expected
                oid = race.v1.commit_id(json.dumps(commit).encode())
                commit["commit_id"] = oid
                expected[oid] = json.dumps(commit)
                path = put("commits", oid, expected[oid].encode())
                if index == 1:
                    second, second_tree = path, tree
            race.verify_export(root, REPO, expected)
            original = second.read_bytes()
            second.unlink()
            with self.assertRaisesRegex(ValueError, "缺少 commits"):
                race.verify_export(root, REPO, expected)
            # 仅改变父 ID 仍能通过提交 ID 复算。
            altered = original.replace(BASE.encode(), race.v1.ZERO.encode())
            self.assertEqual(race.v1.commit_id(altered), race.v1.commit_id(original))
            second.write_bytes(altered)
            with self.assertRaisesRegex(ValueError, "提交原文"):
                race.verify_export(root, REPO, expected)
            second.write_bytes(original)
            second_tree.unlink()
            with self.assertRaisesRegex(ValueError, "缺少 fs"):
                race.verify_export(root, REPO, expected)

    def test_reject_wrong_parents_even_when_ids_match(self):
        requests, commits = scenario()
        def raw():
            return {key: json.dumps(value) for key, value in commits.items()}

        first, second, merged = list(commits.values())
        self.assertEqual(race.parents(raw(), requests, BASE, False), merged)
        for target, mutation in (
            (first, {"parent_id": second["commit_id"]}),
            (second, {"second_parent_id": BASE}),
            (merged, {"second_parent_id": first["commit_id"]}),
            (merged, {"new_merge": 0}),
            (merged, {"conflict": 1}),
            (merged, {"parent_id": second["commit_id"], "second_parent_id": first["commit_id"]}),
        ):
            with self.subTest(change=mutation), patch.dict(target, mutation), self.assertRaises(ValueError):
                race.parents(raw(), requests, BASE, False)

    def test_conflicting_file_and_directory_are_both_preserved(self):
        for user in race.AUTHORS:
            other = f"mix (SFConflict {user} 2026-12-12-18-58-00).txt"
            new_file = user == race.AUTHORS[1]
            names = ["z-已有.txt", "same", "mix.txt", other, "common", "beta", "alpha"]
            files = {"z-已有.txt", "same", "beta", other if new_file else "mix.txt"}
            entries = [{"obj-name": n, "mode": 0o100644 if n in files else 0o40000,
                        "obj-id": race.v1.ZERO} for n in names]
            desc = f'Added or modified "{other}".\n' if new_file else "Auto merge by system"
            merge = {"creator_name": user, "description": desc}
            race.check_listing("conflict", merge, entries)
            for change in ({"obj-name": "mix (1).txt"}, {"mode": entries[2]["mode"]}, {"obj-id": BASE}):
                with patch.dict(entries[3], change), self.assertRaises(ValueError):
                    race.check_listing("conflict", merge, entries)
            with self.assertRaises(ValueError):
                race.check_listing("conflict", dict(merge, description="wrong"), entries)

    def test_failed_original_comparison_never_starts_candidate(self):
        api = SimpleNamespace(REVISION=race.share.REVISION)
        seed = SimpleNamespace(info={"process": {"container": "seed"}})
        with patch.object(race.first, "prepare", return_value=seed), \
                patch.object(race, "run_copy", return_value={}) as run, \
                patch.object(race.cc, "compare", side_effect=ValueError("different")):
            with self.assertRaisesRegex(ValueError, "different"):
                race.run(api, "sqlite", lambda *_: None)
            self.assertEqual([call.args[3] for call in run.call_args_list], [None, None])


if __name__ == "__main__":
    unittest.main()
