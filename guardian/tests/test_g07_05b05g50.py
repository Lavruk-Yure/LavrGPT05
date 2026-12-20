"""G07-05B-05G-50 TEST_ONLY: кілька видимих вікон після Submit TWS."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from guardian import tws_active_recovery as active
from guardian.tests import test_g07_05b05g06 as phases
from guardian.tests.test_g06_30b10 import FakeJAB
from guardian.tests.test_g07_05b05g14 import ready_scan
from guardian.tws_auth_diagnostics import Stage, WorkerDiagnostic


class WindowTransitionTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.bridge = FakeJAB()
        self.record = WorkerDiagnostic()
        self.identity = Mock()
        self.windows = Mock()
        self.pause = Mock(side_effect=self.advance)
        clock = SimpleNamespace(monotonic=lambda: self.now, sleep=self.pause)
        for key, value in (('time', clock), ('target_windows', self.windows)):
            context = patch.object(active, key, value)
            context.start()
            self.addCleanup(context.stop)

    def advance(self, duration):
        self.now += duration

    def observe(self, *, settle=True):
        try:
            return active.await_authenticated_ui(
                self.bridge, 42, self.identity, diagnostic=self.record,
                retry_scan_error=True, settle_windows=settle,
            )
        finally:
            self.assertEqual(self.bridge.outstanding, 0)
            self.assertEqual(self.bridge.clicks, [])

    def test_worker_waits_after_single_submit(self):
        # Модель G06 перевіряє, що submit_form викликано рівно один раз.
        fields = phases.NativeWorkerPhaseTests.check_phase('windows')
        self.assertIn('CODE=OPERATOR_REQUIRED_WINDOW_CHANGE;', fields)
        self.assertIn('RETURN_CODE=1927', fields)
        self.assertGreater(self.now, 0)
        self.assertLessEqual(self.now, 3)

    def test_two_then_one_stable_hwnd_before_real_scan(self):
        self.windows.side_effect = [(1, 2), (1,), (1,), (1,)]
        with patch.object(self.bridge, 'root', wraps=self.bridge.root) as root:
            self.assertEqual(self.observe(), 0)
        root.assert_called_once_with(1)
        self.assertEqual(self.pause.call_args_list, [call(0.5)] * 2)
        self.assertEqual(self.identity.call_count, 4)
        self.assertEqual(self.windows.call_args_list, [call(42)] * 4)
        self.assertEqual(self.record.stage, Stage.POST_SUBMIT_VERIFY)

    def test_changed_singleton_and_reappearing_dialog_reset_stability(self):
        self.windows.side_effect = [(1, 2), (2,), (1,), (1, 2), (1,), (1,), (1,)]
        self.assertEqual(self.observe(), 0)
        self.assertEqual(self.now, 2.5)

    def test_persistent_multiple_windows_never_scanned(self):
        self.windows.return_value = (1, 2)
        with patch.object(active, 'scan') as scan, self.assertRaisesRegex(
            RuntimeError, '^OPERATOR_REQUIRED_WINDOW_CHANGE$',
        ):
            self.observe()
        scan.assert_not_called()
        self.assertLessEqual(self.now, 3)
        self.assertGreater(self.now, 0)
        self.assertEqual(self.record.stage, Stage.POST_SUBMIT_WINDOWS)

    def test_legacy_and_invalid_counts_fail_immediately(self):
        for windows, enabled in (((1, 2), False), ((), True), (tuple(range(9)), True)):
            with self.subTest(windows=windows, enabled=enabled):
                self.windows.return_value = windows
                with self.assertRaisesRegex(RuntimeError, 'OPERATOR_REQUIRED'):
                    self.observe(settle=enabled)
        self.pause.assert_not_called()

    def test_inventory_error_propagates(self):
        self.windows.side_effect = [(1, 2), RuntimeError('WINDOW_COUNT_INVALID')]
        with self.assertRaisesRegex(RuntimeError, '^WINDOW_COUNT_INVALID$'):
            self.observe()
        self.pause.assert_called_once_with(0.5)

    def test_identity_fence_and_coexistence_errors_propagate(self):
        self.windows.return_value = (1, 2)
        for code in ('IDENTITY_CHANGED', 'FENCE_PENDING_REQUIRED', 'LGE_STAMP_CHANGED'):
            with self.subTest(code=code):
                self.identity.side_effect = [None, RuntimeError(code)]
                self.windows.reset_mock()
                with self.assertRaisesRegex(RuntimeError, f'^{code}$'):
                    self.observe()
                self.windows.assert_called_once_with(42)

    def test_single_window_no_delay(self):
        self.windows.return_value = (1,)
        self.assertEqual(self.observe(), 0)
        self.pause.assert_not_called()

    def test_final_verification_stays_strict(self):
        self.windows.side_effect = [(1, 2), (1,), (1,), (1, 2)]
        with self.assertRaisesRegex(RuntimeError, '^WINDOW_CONTEXT_CHANGED$'):
            self.observe()
        self.assertEqual(self.record.stage, Stage.POST_SUBMIT_VERIFY)
        self.assertEqual(self.now, 1)

    def test_second_transition_cannot_restart_wait(self):
        self.windows.side_effect = [(1, 2), (1,), (1,), (1, 2)]
        with (
            patch.object(active, 'scan', return_value=ready_scan(frozenset())) as scan,
            self.assertRaisesRegex(RuntimeError, '^OPERATOR_REQUIRED_WINDOW_CHANGE$'),
        ):
            self.observe()
        scan.assert_called_once()
        self.assertEqual(self.now, 1.5)

    def test_no_extension_of_total_deadline(self):
        self.windows.return_value = (1, 2)
        self.identity.side_effect = lambda: self.advance(active.TIMEOUT - 0.2)
        with self.assertRaisesRegex(RuntimeError, '^OPERATOR_REQUIRED_WINDOW_CHANGE$'):
            self.observe()
        self.pause.assert_not_called()

    def test_scan_error_budget_not_reset_by_transition(self):
        self.windows.side_effect = [(1,), (1, 2), (1,), (1,)]
        with (
            patch.object(active, 'scan', side_effect=[
                RuntimeError('CHILD_UNAVAILABLE'), RuntimeError('JAB_ROOT_TIMEOUT'),
            ]) as scan,
            self.assertRaisesRegex(RuntimeError, '^JAB_ROOT_TIMEOUT$'),
        ):
            self.observe()
        self.assertEqual(scan.call_count, 2)
        self.assertEqual(self.now, 1.5)


if __name__ == '__main__':
    unittest.main()
