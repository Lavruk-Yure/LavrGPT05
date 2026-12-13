"""G07-05A-09: реальна SQLite модель операторського відновлення LGE."""

import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import Mock, patch

from guardian.auth_fence import AuthFence
from guardian.lge_fence_recovery import LgeOperatorFence


class OperatorRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.fence = LgeOperatorFence(self.directory)
        self.fence.provision()
        self.ui = Mock()
        self.guard = Mock()
        self.ui.authenticated_window.return_value = 101, (4,)
        self.confirm = Mock(return_value=True)
        with self.fence:
            self.fence.arm()
            self.fence.claim_submission()

    def recover(self):
        return self.fence.recover(
            self.ui, self.guard, confirm=self.confirm, pause=lambda _: None
        )

    def archives(self):
        return list(self.directory.glob("auth_fence.pending.*.sqlite3"))

    def assert_no_actions(self):
        self.ui.set_password.assert_not_called()
        self.ui.clear_password.assert_not_called()
        self.ui.submit.assert_not_called()

    def test_archive_then_clear(self):
        with self.fence:
            archive = self.recover()
            self.assertFalse(self.fence.pending())
            archives = self.archives()
            self.assertEqual(len(archives), 1)
            self.assertTrue(archives[0].samefile(archive))
            with closing(sqlite3.connect(archive)) as copy:
                self.assertEqual(
                    copy.execute("SELECT * FROM fence").fetchall(), [(1, 1)]
                )
            self.assert_no_actions()
        with AuthFence(self.directory) as original:
            self.assertFalse(original.pending())
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, "INHERITED_PENDING_REQUIRED"):
                self.recover()
        archives = self.archives()
        self.assertEqual(len(archives), 1)
        self.assertTrue(archives[0].samefile(archive))

    def test_decline_or_nonboolean_keeps_pending(self):
        with self.fence:
            for result in (False, 1):
                with self.subTest(result=result):
                    self.confirm.return_value = result
                    with self.assertRaisesRegex(
                        RuntimeError, "OPERATOR_CONFIRMATION_REQUIRED"
                    ):
                        self.recover()
                    self.assertTrue(self.fence.pending())
            self.assertEqual(self.archives(), [])
            self.assert_no_actions()

    def test_login_or_identity_change_blocks(self):
        with self.fence:
            self.ui.authenticated_window.return_value = None
            with self.assertRaisesRegex(RuntimeError, "AUTHENTICATED_UI_REQUIRED"):
                self.recover()
            self.ui.authenticated_window.return_value = 101, (4,)
            self.guard.verify.side_effect = RuntimeError("IDENTITY_CHANGED")
            with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
                self.recover()
            self.confirm.assert_not_called()
            self.assertTrue(self.fence.pending())
            self.assertEqual(self.archives(), [])
            self.assert_no_actions()

    def test_window_change_after_archive_keeps_pending(self):
        self.ui.authenticated_window.side_effect = [
            (101, (4,)),
            (101, (4,)),
            (101, (4,)),
            (102, (5,)),
        ]
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, "AUTHENTICATED_UI_CHANGED"):
                self.recover()
            self.assertTrue(self.fence.pending())
            self.assertEqual(len(self.archives()), 1)
            self.assert_no_actions()

    def test_archive_failure_keeps_pending(self):
        with self.fence:
            with patch.object(self.fence, "archive_pending", side_effect=OSError):
                with self.assertRaises(OSError):
                    self.recover()
            self.assertTrue(self.fence.pending())
            self.assert_no_actions()

    def test_current_owner_cannot_use_operator_recovery(self):
        with self.fence:
            self.recover()
            self.fence.arm()
            with self.assertRaisesRegex(RuntimeError, "INHERITED_PENDING_REQUIRED"):
                self.recover()
            self.assertTrue(self.fence.pending())
            self.assert_no_actions()


if __name__ == "__main__":
    unittest.main()
