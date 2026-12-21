"""H05 FIX02. Simulate the login HWND disappearing without touching real UI."""
import unittest
from unittest.mock import Mock

from guardian.lge_main_wait_test_only import wait_new_window


class TestTransition(unittest.TestCase):
    def setUp(self):
        self.guard = Mock()
        self.check = Mock()
        self.now = 0.0

    def advance(self, delay):
        self.now += delay

    def wait(self):
        return wait_new_window(
            self.guard, 10, self.check, clock=lambda: self.now, pause=self.advance,
        )

    def test_late_window(self):
        self.guard.window.side_effect = [10] * 170 + [20, 20]
        self.assertEqual(self.wait(), 20)
        self.assertGreater(self.now, 45)

    def test_changed_window(self):
        self.guard.window.side_effect = [
            10, 20, RuntimeError('LGE_WINDOW_CHANGED'), 20, 30, 30,
        ]
        self.assertEqual(self.wait(), 30)

    def test_overlap(self):
        self.guard.window.side_effect = [
            20, RuntimeError('LGE_WINDOW_AMBIGUOUS'), 20, 20,
        ]
        self.assertEqual(self.wait(), 20)
        self.assertEqual(self.guard.window.call_count, 4)

    def test_same_window_timeout(self):
        self.guard.window.return_value = 10
        with self.assertRaisesRegex(RuntimeError, 'LGE_AUTH_OUTCOME_UNKNOWN'):
            self.wait()

    def test_identity_failure(self):
        self.guard.window.side_effect = RuntimeError('LGE_GROUP_CHANGED')
        with self.assertRaisesRegex(RuntimeError, 'LGE_GROUP_CHANGED'):
            self.wait()

    def test_stop_before_success(self):
        self.guard.window.return_value = 20
        self.check.side_effect = [None, None, None, RuntimeError('STOP')]
        with self.assertRaisesRegex(RuntimeError, 'STOP'):
            self.wait()

    def test_deadline_during_read(self):
        def window():
            self.advance(40)
            return 20

        self.guard.window.side_effect = window
        with self.assertRaisesRegex(RuntimeError, 'LGE_AUTH_OUTCOME_UNKNOWN'):
            self.wait()
