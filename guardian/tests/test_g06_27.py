"""G06-27 TEST_ONLY: повторна перевірка перед синтетичною дією.

Реальні IdentityGuard, verify_target та тимчасовий AuthFence.
Inventory, вікна, метадані й дія — лише модельні. Немає credentials.
"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

from guardian.auth_fence import AuthFence
from guardian.native_recovery import verify_target
from guardian.process_identity import IdentityGuard, NativeIdentity
from guardian.process_monitor import ProcessIdentity
from guardian.tests.test_g06_26 import FIELDS, LIVE, PAPER
from guardian.tws_form import FORM_CANDIDATE, check_form

PATH = r'C:\Jts\tws.exe'
GATEWAY = r'C:\Jts\ibgateway\1050\ibgateway.exe'
OWNER = NativeIdentity(1, r'C:\Guardian\Guardian.exe', 2, 100, b'test-sid')
TARGET = NativeIdentity(2, PATH, 2, 200, b'test-sid')
PROCESS = ProcessIdentity(2, PATH, 2)


def rechecked_mock_attempt(fence, backend, guard, windows, read_form,
                           permitted, action):
    """Модель: до PENDING і після нього — окремі перевірки.

    Помилка або непридатна форма після arm залишає PENDING. Дія лише mock.
    Перевірки не гарантують атомарності з реальним Windows/JAB-викликом.
    """
    if permitted is not True or fence.pending():
        return False

    def inspect(expected_windows=None):
        target = verify_target(backend, guard, PATH)
        before = windows(target.pid)
        if len(before) != 1 or (expected_windows is not None
                               and before != expected_windows):
            raise RuntimeError('WINDOW_CONTEXT_CHANGED')
        controls, fields = read_form(before[0])
        verify_target(backend, guard, PATH)
        if windows(target.pid) != before:
            raise RuntimeError('WINDOW_CONTEXT_CHANGED')
        verify_target(backend, guard, PATH)
        return before, check_form(controls, fields)

    initial_windows, result = inspect()
    if result != FORM_CANDIDATE:
        return False
    fence.arm()
    if not fence.pending():
        raise RuntimeError('FENCE_PENDING_REQUIRED')
    _, result = inspect(initial_windows)
    if result != FORM_CANDIDATE:
        return False
    if not fence.pending():
        raise RuntimeError('FENCE_PENDING_REQUIRED')
    verify_target(backend, guard, PATH)
    action()
    return True


class RecheckTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='lge-g06-27-')
        self.addCleanup(folder.cleanup)
        self.fence = AuthFence(Path(folder.name))
        self.fence.provision()
        self.entries = {1: OWNER, 2: TARGET}
        self.api = Mock()
        self.api.read.side_effect = self.entries.__getitem__
        self.guard = IdentityGuard(self.api, 'TWS', PATH, 2, owner_pid=1)
        self.backend = Mock(session_id=2)
        self.backend.snapshot.return_value = [PROCESS]
        self.windows = Mock(return_value=(100,))
        self.form = Mock(return_value=(PAPER, FIELDS))
        self.action = Mock(side_effect=self.assert_pending)

    def assert_pending(self):
        self.assertTrue(self.fence.pending())

    def attempt(self, permitted=True):
        return rechecked_mock_attempt(
            self.fence, self.backend, self.guard, self.windows,
            self.form, permitted, self.action,
        )

    def second_form_changes(self, change):
        def read(_hwnd):
            if self.form.call_count == 2:
                change()
            return PAPER, FIELDS
        self.form.side_effect = read

    def test_stable_paper_once(self):
        with self.fence:
            self.assertTrue(self.attempt())
            self.assertTrue(self.fence.pending())
            self.assertFalse(self.attempt())
        self.action.assert_called_once_with()
        self.assertEqual(self.form.call_count, 2)

    def test_no_permission(self):
        with self.fence:
            self.assertFalse(self.attempt(False))
            self.assertFalse(self.fence.pending())
        self.form.assert_not_called()
        self.action.assert_not_called()

    def test_initial_live_does_not_arm(self):
        self.form.return_value = LIVE, FIELDS
        with self.fence:
            self.assertFalse(self.attempt())
            self.assertFalse(self.fence.pending())
        self.action.assert_not_called()

    def test_initial_window_ambiguous(self):
        self.windows.return_value = (100, 101)
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'WINDOW_CONTEXT_CHANGED'):
                self.attempt()
            self.assertFalse(self.fence.pending())
        self.action.assert_not_called()

    def test_initial_identity_changed(self):
        self.entries[2] = replace(TARGET, created=201)
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'IDENTITY_CHANGED'):
                self.attempt()
            self.assertFalse(self.fence.pending())
        self.action.assert_not_called()

    def test_mode_changes_after_arm(self):
        self.form.side_effect = [(PAPER, FIELDS), (LIVE, FIELDS)]
        with self.fence:
            self.assertFalse(self.attempt())
            self.assertTrue(self.fence.pending())
        self.action.assert_not_called()

    def test_field_changes_after_arm(self):
        self.form.side_effect = [(PAPER, FIELDS), (PAPER, FIELDS[:1])]
        with self.fence:
            self.assertFalse(self.attempt())
            self.assertTrue(self.fence.pending())
        self.action.assert_not_called()

    def test_reused_pid_after_arm(self):
        self.second_form_changes(lambda: self.entries.update({
            2: replace(TARGET, created=201),
        }))
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'IDENTITY_CHANGED'):
                self.attempt()
            self.assertTrue(self.fence.pending())
        self.action.assert_not_called()

    def test_owner_changes_after_arm(self):
        self.second_form_changes(lambda: self.entries.update({
            1: replace(OWNER, created=101),
        }))
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'IDENTITY_CHANGED'):
                self.attempt()
            self.assertTrue(self.fence.pending())
        self.action.assert_not_called()

    def test_gateway_appears_after_arm(self):
        self.second_form_changes(lambda: setattr(
            self.backend.snapshot, 'return_value',
            [PROCESS, ProcessIdentity(3, GATEWAY, 2)],
        ))
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'TARGET_ABSENT_OR_AMBIGUOUS'):
                self.attempt()
            self.assertTrue(self.fence.pending())
        self.action.assert_not_called()

    def test_window_replaced_between_checks(self):
        self.windows.side_effect = [(100,), (100,), (101,)]
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'WINDOW_CONTEXT_CHANGED'):
                self.attempt()
            self.assertTrue(self.fence.pending())
        self.action.assert_not_called()

    def test_window_changes_during_recheck(self):
        self.windows.side_effect = [(100,), (100,), (100,), (101,)]
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'WINDOW_CONTEXT_CHANGED'):
                self.attempt()
            self.assertTrue(self.fence.pending())
        self.action.assert_not_called()

    def test_read_failure_after_arm_persists(self):
        self.form.side_effect = [(PAPER, FIELDS), OSError('MOCK_READ_FAILED')]
        with self.fence:
            with self.assertRaisesRegex(OSError, 'MOCK_READ_FAILED'):
                self.attempt()
            self.assertTrue(self.fence.pending())
        with self.fence:
            self.assertTrue(self.fence.pending())
            self.assertFalse(self.attempt())
        self.action.assert_not_called()


if __name__ == '__main__':
    unittest.main()
