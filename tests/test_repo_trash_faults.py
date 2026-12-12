"""拒写回放自身的负例。"""

from collections import defaultdict
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from uuid import UUID

if __package__:
    from . import repo_trash_faults as faults, read_rpc_matrix as rpc
else:
    import repo_trash_faults as faults
    import read_rpc_matrix as rpc

API = SimpleNamespace(REVISION=faults.fx.share.REVISION, canonical=rpc.canonical,
                      digest=lambda value: rpc.sha(rpc.canonical(value)))
IDS = [str(UUID(int=i + 1)) for i in range(9)]


def sample():
    calls, rows = [], defaultdict(list)
    for i, (_, _, msg, counts) in enumerate(faults.FAULTS):
        raw = {"ret": -1, "err_code": 500, "err_msg": msg} if msg else {"ret": 0}
        calls.append({"text": faults.fx.first.compact(raw), "typed": {"error": msg} if msg else raw})
        for table, count in zip(faults.TABLES, counts, strict=True):
            if count == "1":
                rows[table].append([i, IDS[i]])
    return calls, rows


class FaultTests(unittest.TestCase):
    def test_targets_are_distinct_and_bound_to_one_statement(self):
        for mysql in (False, True):
            sql = list(faults.triggers(IDS, mysql))
            self.assertEqual(len(sql), 9)
            for i, stmt in enumerate(sql):
                prefix = "OLD" if i in (6, 7) else "NEW"
                self.assertIn(f"{prefix}.repo_id='{IDS[i]}'", stmt)
                self.assertIn("SIGNAL SQLSTATE" if mysql else "RAISE(ABORT", stmt)
            for invalid in (IDS[:-1], [IDS[0]] * 9, [*IDS[:-1], "broken"]):
                with self.assertRaises(ValueError):
                    list(faults.triggers(invalid, mysql))

    def test_keeps_partial_commit_and_rollback_distinct(self):
        calls, rows = sample()
        cases = faults.check(API, IDS, calls, rows)
        self.assertEqual([c["counts"] for c in cases], ["01111100"] + ["00000010"] * 6 + ["11110110", "00000000"])
        self.assertEqual([c["error"] for c in cases], [None] + [500] * 7 + [None])
        for i in range(len(IDS)):
            changed = deepcopy(rows)
            changed["Repo"].append([100, IDS[i]])
            with self.assertRaises(ValueError):
                faults.check(API, IDS, calls, changed)
        for key, bad in (("text", '{"ret": 0}'), ("typed", {"ret": False})):
            changed = deepcopy(calls)
            changed[0][key] = bad
            with self.assertRaises(ValueError):
                faults.check(API, IDS, changed, rows)

    def test_baseline_divergence_blocks_candidate(self):
        seed = SimpleNamespace(info={"process": {"container": "seed"}})
        with patch.object(faults, "prepare", return_value=seed), patch.object(
            faults, "copy_run", side_effect=[{"state_sha256": "a"}, {"state_sha256": "b"}]
        ) as copy:
            with self.assertRaisesRegex(ValueError, "自增状态"):
                faults.run(API, "mysql", object())
            self.assertEqual(copy.call_count, 2)
            self.assertTrue(all(c.args[2] is None for c in copy.call_args_list))
