"""G06-30C3 TEST_ONLY: Protected Submit з реальними IdentityGuard та AuthFence.

Windows inventory, API ідентичності, HWND, форма, введення і click — моделі.
Без JAB, credentials, production-сховища та брокерських запитів.
"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from guardian.auth_fence import AuthFence
from guardian.native_recovery import verify_target
from guardian.process_identity import IdentityGuard
from guardian.process_monitor import ProcessIdentity
from guardian.tests.test_g06_27 import GATEWAY, OWNER, PATH, PROCESS, TARGET
from guardian.tests.test_g06_30c1 import SNAPSHOT, SubmitModel


class RealIdentitySubmitTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='lge-g06-30c3-')
        self.addCleanup(folder.cleanup)
        self.fence = AuthFence(Path(folder.name))
        self.fence.provision()
        self.model = SubmitModel(self.fence)
        self.entries = {1: OWNER, 2: TARGET}
        self.api = Mock()
        self.api.read.side_effect = self.entries.__getitem__
        self.guard = IdentityGuard(self.api, 'TWS', PATH, 2, owner_pid=1)
        self.backend = Mock(session_id=2)
        self.backend.snapshot.return_value = [PROCESS]
        self.windows = Mock(return_value=(100,))
        self.expected_windows = None
        self.observe = Mock(return_value=SNAPSHOT)
        self.click = Mock(side_effect=self.mock_click)

    def verify(self):
        target = verify_target(self.backend, self.guard, PATH)
        if self.windows(target.pid) != self.expected_windows:
            raise RuntimeError('WINDOW_CONTEXT_CHANGED')
        verify_target(self.backend, self.guard, PATH)

    def prepare(self):
        target = verify_target(self.backend, self.guard, PATH)
        self.expected_windows = self.windows(target.pid)
        if len(self.expected_windows) != 1:
            raise RuntimeError('WINDOW_CONTEXT_CHANGED')
        self.verify()
        self.assertTrue(self.model.begin(True))
        self.assertTrue(self.model.confirm_input(True))

    def mock_click(self, _ref):
        self.assertTrue(self.fence.pending())
        return True

    def submit(self):
        return self.model.submit(self.verify, self.observe, self.click)

    def change_on_read(self, number, change):
        def observe():
            if self.observe.call_count == number:
                change()
            return SNAPSHOT

        self.observe.side_effect = observe

    def assert_blocked_pending(self, reason):
        with self.assertRaisesRegex(RuntimeError, reason):
            self.submit()
        self.assertFalse(self.submit())
        self.assertTrue(self.fence.pending())
        self.click.assert_not_called()

    def test_stable_identity_one_submit(self):
        with self.fence:
            self.prepare()
            self.assertTrue(self.submit())
            self.assertFalse(self.submit())
            self.assertTrue(self.fence.pending())
        self.click.assert_called_once_with(SNAPSHOT[2])
        self.assertEqual(self.observe.call_count, 2)

    def test_initial_reused_pid_leaves_clear(self):
        self.entries[2] = replace(TARGET, created=201)
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'IDENTITY_CHANGED'):
                self.prepare()
            self.assertFalse(self.fence.pending())
            self.assertFalse(self.submit())
        self.click.assert_not_called()

    def test_initial_ambiguous_window_leaves_clear(self):
        self.windows.return_value = (100, 101)
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'WINDOW_CONTEXT_CHANGED'):
                self.prepare()
            self.assertFalse(self.fence.pending())
            self.assertFalse(self.submit())
        self.click.assert_not_called()

    def test_reused_pid_during_first_form_read(self):
        with self.fence:
            self.prepare()
            self.change_on_read(1, lambda: self.entries.update({
                2: replace(TARGET, created=201),
            }))
            self.assert_blocked_pending('IDENTITY_CHANGED')

    def test_owner_changed_during_second_form_read(self):
        with self.fence:
            self.prepare()
            self.change_on_read(2, lambda: self.entries.update({
                1: replace(OWNER, created=101),
            }))
            self.assert_blocked_pending('IDENTITY_CHANGED')

    def test_gateway_appears_during_second_form_read(self):
        with self.fence:
            self.prepare()
            self.change_on_read(2, lambda: setattr(
                self.backend.snapshot, 'return_value',
                [PROCESS, ProcessIdentity(3, GATEWAY, 2)],
            ))
            self.assert_blocked_pending('TARGET_ABSENT_OR_AMBIGUOUS')

    def test_window_changed_during_second_form_read(self):
        with self.fence:
            self.prepare()
            self.change_on_read(2, lambda: setattr(
                self.windows, 'return_value', (101,),
            ))
            self.assert_blocked_pending('WINDOW_CONTEXT_CHANGED')

    def test_window_changed_at_final_verification(self):
        with self.fence:
            self.prepare()
            self.windows.side_effect = [(100,)] * 4 + [(101,)]
            self.assert_blocked_pending('WINDOW_CONTEXT_CHANGED')
            self.assertEqual(self.observe.call_count, 2)


if __name__ == '__main__':
    unittest.main()
