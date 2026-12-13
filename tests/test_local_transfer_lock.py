"""受控并发只调用一次移动，所有退出路径都先释放持锁事务。"""
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

if __package__:
    from . import local_transfer_lock as lock
else:
    import local_transfer_lock as lock


class LockTests(unittest.TestCase):
    def setUp(self):
        self.released = Event()
        self.db = Mock()
        self.session = SimpleNamespace(db=self.db, state=SimpleNamespace(views={"origin": {}}),
                                       batch=Mock(side_effect=self.execute))
        self.change = SimpleNamespace(name="C-move", into_view=True, request=lambda: ["move"])
        self.guard = patch.object(lock, "locked", self.hold)
        self.guard.start()
        self.addCleanup(self.guard.stop)

    @contextmanager
    def hold(self, db, origin):
        self.assertIs(db, self.db)
        self.assertIs(origin, self.session.state.views["origin"])
        try:
            yield
        finally:
            self.released.set()

    def execute(self, requests):
        self.assertTrue(self.released.wait(2))
        return requests

    def test_release_only_after_both_waiters(self):
        self.db._admin.side_effect = [b"1\n", b"2\n"]
        self.assertEqual(lock.batch(self.session, self.change), [["move"]])
        self.assertEqual(self.db._admin.call_count, 2)
        self.session.batch.assert_called_once_with([["move"]])

    def test_one_waiter_times_out_and_unlocks(self):
        self.db._admin.return_value = b"1\n"
        with patch.object(lock.time, "monotonic", side_effect=[0, 13]):
            self.assertRaises(TimeoutError, lock.batch, self.session, self.change)
        self.assertTrue(self.released.is_set())
        self.session.batch.assert_called_once()

    def test_rpc_exception_is_preserved(self):
        self.session.batch.side_effect = ValueError("RPC failed")
        self.db._admin.return_value = b"0\n"
        with self.assertRaisesRegex(ValueError, "RPC failed"):
            lock.batch(self.session, self.change)
        self.assertTrue(self.released.is_set())

    def test_refuse_other_modes(self):
        self.change.into_view = False
        self.assertRaises(ValueError, lock.batch, self.session, self.change)
        self.change.into_view = True
        self.session.db = None
        self.assertRaises(ValueError, lock.batch, self.session, self.change)
        self.session.batch.assert_not_called()

    def test_wrong_head_rollback_before_rpc(self):
        self.guard.stop()
        self.db.container_id = "db"
        self.db.env = {"SEAFILE_MYSQL_DB_USER": "fixture", "SEAFILE_MYSQL_DB_PASSWORD": "fixture"}
        self.session.state.views["origin"] = {"repo": "00000000-0000-4000-8000-000000000001", "head": "a" * 40}
        with patch.object(lock.subprocess, "Popen") as popen, patch.object(lock.select, "select", return_value=([1], [], [])):
            proc = popen.return_value.__enter__.return_value
            proc.returncode = 0
            proc.stdout.readline.return_value = b"wrong\n"
            self.assertRaisesRegex(RuntimeError, "预期分支头", lock.batch, self.session, self.change)
            proc.communicate.assert_called_once_with(b"ROLLBACK;\n", timeout=10)
        self.session.batch.assert_not_called()
