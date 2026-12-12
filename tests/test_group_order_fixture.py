"""固定成员查询输入、持久化和批量列表的独立断言。"""

from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

if __package__:
    from . import group_order_fixture as fixture
else:
    import group_order_fixture as fixture


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class GroupOrderTest(unittest.TestCase):
    def test_batch_sizes_and_distributions(self):
        cases = fixture.batch_steps()
        data = {s["name"]: json.loads(s["request"][1]) for s in cases}
        self.assertEqual(37, len(cases))
        self.assertEqual(len(cases), len(data))
        self.assertEqual({"get_groups_members"}, {s["request"][0] for s in cases})
        for n in (1, 2, 9215, 9216, 9217, 32766, 32767, 65535, 65536):
            self.assertEqual(data[f"ids-{n}"], list(range(1, n + 1)))
        for n in (9215, 9216, 32767, 65536):
            self.assertEqual(data[f"descending-{n}"], list(range(n, 0, -1)))
            self.assertEqual(data[f"repeat-{n}"], ([2, 1, 2] * n)[:n])
            self.assertEqual(data[f"sparse-{n}"], [2, 1] + [7 * i for i in range(2, n)])

    def test_analysis_on_separate_databases(self):
        for extra in (False, True):
            with self.subTest(extra=extra), TemporaryDirectory() as tmp:
                root = Path(tmp)
                path = root / fixture.groups.cc.PATHS["groupmgr.db"]
                path.parent.mkdir(parents=True)
                with closing(sqlite3.connect(path)) as conn:
                    conn.executescript("""
                        CREATE TABLE GroupUser(group_id INTEGER, user_name TEXT);
                        CREATE UNIQUE INDEX groupid_username_indx ON GroupUser(group_id,user_name);
                        CREATE INDEX username_indx ON GroupUser(user_name);
                        INSERT INTO GroupUser VALUES (1,'o'),(2,'o'),(2,'r'),(2,'m'),(3,'o');
                    """)
                stats = fixture.analyze(root, extra)
                self.assertEqual("custom_group_member" in stats, extra)
                with closing(sqlite3.connect(path)) as conn:
                    self.assertEqual(dict(conn.execute("SELECT idx,stat FROM sqlite_stat1")), stats)
                    conn.execute("DELETE FROM GroupUser")
                    conn.commit()
                with self.assertRaisesRegex(ValueError, "统计"):
                    fixture.analyze(root, False)

    def test_empty_duplicate_missing_or_extra_members_are_rejected(self):
        def check(names, key="ids-2"):
            rows = [{"group_id": 0, "user_name": name + "@example.test", "is_staff": 0} for name in names]
            fixture.check_batches(self, [{"name": key, "decoded": digest({"ret": rows})}])

        check(["owner"], "ids-1")
        check(["owner", "member", "reader"])
        check(["member", "owner", "reader"])
        for names in ([], ["owner"], ["owner", "owner", "reader"], ["owner", "member", "reader", "guest"]):
            with self.assertRaisesRegex(ValueError, "成员"):
                check(names)

    def test_member_transition_and_literal_prefix(self):
        plan = fixture.member_profile()
        cases = {}
        self.assertEqual([len(plan[phase]) for phase in fixture.groups.PHASES], [14, 1, 2, 1])
        for phase, steps in plan.items():
            for step in steps:
                name = step["name"]
                row = cases[name] = {"name": name}
                if "inspect" in step:
                    present = name not in ("c-removes-name", "absent-after-c")
                    row["inspect"] = {"member": digest([[fixture.MEMBER]] if present else [])}
                if step["request"][0] == "is_group_user":
                    row["decoded"] = digest({"ret": int(phase != "verify")})
                if name in ("insert-name", "c-removes-name"):
                    row["decoded"] = digest({"ret": 0})
                if name.startswith("prefix-"):
                    match = name in ("prefix-d", "prefix-pair")
                    value = [{"group_id": 3, "user_name": fixture.MEMBER, "is_staff": 0}] if match else []
                    row.update(raw="matched" if match else digest({"ret": None}), decoded=digest({"ret": value}))
        fixture.check_members(self, list(cases.values()), "sqlite")
        with self.assertRaisesRegex(ValueError, "反斜杠"):
            fixture.check_members(self, list(cases.values()), "mysql")
        with patch.dict(cases["prefix-escaped"], {key: cases["prefix-d"][key] for key in ("raw", "decoded")}):
            fixture.check_members(self, list(cases.values()), "mysql")
            with self.assertRaisesRegex(ValueError, "反斜杠"):
                fixture.check_members(self, list(cases.values()), "sqlite")
        for name, field in (("insert-name", "inspect"), ("name-restart", "decoded"),
                            ("prefix-pair", "raw"), ("prefix-full-name", "raw"), ("prefix-d", "decoded"),
                            ("c-removes-name", "decoded"),
                            ("c-removes-name", "inspect"), ("absent-after-c", "decoded")):
            with patch.dict(cases[name], {field: {"member": "other"}}), self.assertRaises(ValueError):
                fixture.check_members(self, list(cases.values()), "sqlite")

    def test_tree_expands_every_path_and_retains_the_control(self):
        for backend, ceiling in (("sqlite", 250000), ("mysql", 65535)):
            depth, leaves = fixture.TREES[backend]
            self.assertLessEqual(depth * (leaves - 1), ceiling)
            self.assertGreater(depth * leaves, ceiling)
            with closing(sqlite3.connect(":memory:")) as db:
                db.executescript('''
                    CREATE TABLE "Group" (group_id PRIMARY KEY, group_name, creator_name, timestamp, parent_group_id);
                    CREATE TABLE GroupStructure (group_id PRIMARY KEY, path);
                    CREATE TABLE GroupUser (group_id, user_name, is_staff);
                ''')
                db.executescript(fixture.department_sql(depth, leaves))
                first = fixture.inheritance_profile(depth)["steps"][0]["request"][1]
                self.assertEqual(first, 4 + depth - 1)
                rows = db.execute("SELECT user_name, path, g.group_id, g.parent_group_id FROM GroupUser "
                                  'JOIN GroupStructure USING(group_id) JOIN "Group" g USING(group_id)')
                user_ids = {"many@example.test": set(), "fewer@example.test": set()}
                for name, path, node, parent in rows:
                    self.assertEqual(list(map(int, path.split(","))), [*range(4, first), node])
                    self.assertEqual(parent, first - 1)
                    user_ids[name].add(node)
                self.assertEqual(user_ids["many@example.test"], set(range(first, first + leaves)))
                self.assertEqual(user_ids["fewer@example.test"], set(range(first, first + leaves - 1)))

    def test_rejects_missing_or_false_inherited_member(self):
        cases = [dict.fromkeys(("raw", "decoded"), digest({"ret": n})) for n in (1, 0, 1, 1)]
        fixture.check_inheritance(self, cases)
        for bad in (cases[:-1], cases[::-1], cases + cases):
            with self.assertRaisesRegex(ValueError, "继承"):
                fixture.check_inheritance(self, bad)
        for field in ("raw", "decoded"):
            with patch.dict(cases[-1], {field: digest({"ret": 0})}), self.assertRaisesRegex(ValueError, "继承"):
                fixture.check_inheritance(self, cases)

    digest = staticmethod(digest)


if __name__ == "__main__":
    unittest.main()
