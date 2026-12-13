"""保留原版 v7 的作者、客户端上传和接管顺序，只改变新增的 Seahub 昵称输入。"""

from copy import deepcopy
import json
import unittest

if __package__:
    from . import conflict_nickname_fixture as fixture
else:
    import conflict_nickname_fixture as fixture

plans, probe = fixture.sync.plans, fixture.probe
CONFLICT = fixture.CONFLICT
NAME = "shared.report (SFConflict 林 青 2026-11-25-16-50-30).txt"


class NicknameFixture(unittest.TestCase):
    def test_new_name_does_not_change_inputs_or_modifiers(self):
        plain = plans.plan()
        live = plans.plan(nickname=probe.NICKNAME)
        self.assertEqual(plain[plans.TRANSFER], live[plans.TRANSFER])
        for phase in plans.PHASES:
            self.assertEqual(plain[CONFLICT][phase], live[CONFLICT][phase])
        old, new = (spec[CONFLICT]["symbols"] for spec in (plain, live))
        self.assertEqual({k for k in old.keys() | new.keys() if old.get(k) != new.get(k)},
                         {"merge_root_id", "conflict_name"})
        self.assertEqual(old["merge_root_id"], "9a19660c15c3dde180c6a59f495e3983cdc25c69")
        self.assertEqual(new["merge_root_id"], "6cc85fb35cdd788004fe15acf8fa0bab79628fc4")
        self.assertEqual(new["conflict_name"], NAME)
        left, right = plans.merged_root(new)["dirents"]
        self.assertEqual([left["name"], right["name"]], ["shared.report.txt", NAME])
        self.assertEqual(left["modifier"], right["modifier"])
        self.assertEqual(right["modifier"], "owner@example.test")
        commit = plans.expected_merge(new, 712)
        self.assertEqual(commit["creator_name"], right["modifier"])
        self.assertEqual(commit["description"], f'Added or modified "{NAME}".\n')
        self.assertIn(NAME.encode(), json.dumps(commit, ensure_ascii=False).encode())

    def test_callback_and_reopened_branch_belong_to_this_merge(self):
        s = plans.plan(nickname=probe.NICKNAME)[CONFLICT]["symbols"]
        merge = plans.expected_merge(s, 123)
        head = merge["commit_id"]
        hub = dict(probe.EXPECTED, pid=4, hub_pid=5, redis_pid=6, peer_pid=4, backend="sqlite",
                   python="3.12.12", client=probe.CLIENT, client_sha256=probe.CLIENT_SHA256, calls=1)
        ok = {"processes": [{"pid": 4, "seahub": hub}, {}, {}],
              "http": {"right-publish": {"merge": merge}}, "writes": {"right-publish": {"head": head}},
              "stopped": {p: {"head": head} for p in plans.PHASES}}
        fixture.check_copy("sqlite", ok, s)
        for path, value in [
            (("processes", 0, "seahub", "peer_pid"), 1),
            (("processes", 0, "seahub", "calls"), 2),
            (("processes", 0, "seahub", "name_matches"), False),
            (("processes", 1, "seahub"), hub),
            (("http", "right-publish", "merge", "creator_name"), probe.NICKNAME),
            (("http", "right-publish", "merge", "second_parent_id"), None),
            (("writes", "right-publish", "head"), s["right_commit_id"]),
            (("stopped", "after_c_handoff", "head"), s["left_commit_id"]),
        ]:
            changed = node = deepcopy(ok)
            for key in path[:-1]:
                node = node[key]
            node[path[-1]] = value
            with self.subTest(path=path), self.assertRaises(ValueError):
                fixture.check_copy("sqlite", changed, s)
