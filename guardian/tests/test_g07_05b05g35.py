"""G07-05B-05G-35 TEST_ONLY: повтор читання після CHILD_UNAVAILABLE."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from guardian import tws_active_recovery as active
from guardian.tests.test_g06_30b10 import FakeJAB, node
from guardian.tests.test_g07_05b05g14 import ready_scan
from guardian.tws_auth_diagnostics import Stage, WorkerDiagnostic


class PostSubmitChildTests(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeJAB()
        self.identity = Mock()
        self.windows = Mock(return_value=(1,))
        self.clock = Mock(return_value=0)
        self.pause = Mock()
        self.diagnostic = WorkerDiagnostic()
        for name, replacement in (
            ('target_windows', self.windows),
            ('time', SimpleNamespace(monotonic=self.clock, sleep=self.pause)),
        ):
            context = patch.object(active, name, replacement)
            context.start()
            self.addCleanup(context.stop)

    def observe(self, *, retry=True):
        try:
            return active.await_authenticated_ui(
                self.bridge, 42, self.identity, diagnostic=self.diagnostic,
                retry_scan_error=retry,
            )
        finally:
            self.assertEqual(self.bridge.outstanding, 0)
            self.assertEqual(self.bridge.clicks, [])

    def test_real_scan_releases_retained_ref_before_retry(self):
        # Помилка після збереження DATA ref: повтор лише з нового root.
        main = self.bridge.main
        main.children += (node('label', 'extra'),)
        main.childrenCount = len(main.children)
        original = self.bridge.child
        failed = False

        def read_child(vm, ref, index):
            nonlocal failed
            if ref is main and index == 4 and not failed:
                self.assertEqual(self.bridge.outstanding, 2)
                failed = True
                return 0
            return original(vm, ref, index)

        def check_pause(seconds):
            self.assertEqual(seconds, 0.5)
            self.assertEqual(self.bridge.outstanding, 0)

        self.pause.side_effect = check_pause
        with (
            patch.object(self.bridge, 'child', side_effect=read_child),
            patch.object(self.bridge, 'root', wraps=self.bridge.root) as root,
        ):
            self.assertEqual(self.observe(), 0)
        self.assertTrue(failed)
        self.assertEqual(root.call_args_list, [call(1), call(1)])
        self.assertEqual(self.identity.call_count, 3)
        self.assertEqual(self.windows.call_args_list, [call(42)] * 3)
        self.pause.assert_called_once_with(0.5)
        self.assertEqual(self.diagnostic.stage, Stage.POST_SUBMIT_VERIFY)

    def test_persistent_child_failure_blocks_after_one_retry(self):
        with (
            patch.object(active, 'scan',
                         side_effect=RuntimeError('CHILD_UNAVAILABLE')) as scan,
            self.assertRaisesRegex(RuntimeError, '^CHILD_UNAVAILABLE$'),
        ):
            self.observe()
        self.assertEqual(scan.call_count, 2)
        self.pause.assert_called_once_with(0.5)
        self.assertEqual(self.diagnostic.stage, Stage.POST_SUBMIT_SCAN)

    def test_both_errors_share_one_retry_budget(self):
        for first, second in (
            ('JAB_ROOT_TIMEOUT', 'CHILD_UNAVAILABLE'),
            ('CHILD_UNAVAILABLE', 'JAB_ROOT_TIMEOUT'),
        ):
            with self.subTest(first=first, second=second):
                self.pause.reset_mock()
                with (
                    patch.object(active, 'scan', side_effect=[
                        RuntimeError(first), RuntimeError(second),
                    ]) as scan,
                    self.assertRaisesRegex(RuntimeError, f'^{second}$'),
                ):
                    self.observe()
                self.assertEqual(scan.call_count, 2)
                self.pause.assert_called_once_with(0.5)

    def test_legacy_child_failure_does_not_retry(self):
        with (
            patch.object(active, 'scan',
                         side_effect=RuntimeError('CHILD_UNAVAILABLE')) as scan,
            self.assertRaisesRegex(RuntimeError, '^CHILD_UNAVAILABLE$'),
        ):
            self.observe(retry=False)
        scan.assert_called_once()
        self.pause.assert_not_called()

    def test_changed_identity_or_fence_blocks_retry(self):
        for code in ('IDENTITY_CHANGED', 'FENCE_PENDING_REQUIRED',
                     'LGE_GROUP_CHANGED'):
            with self.subTest(code=code):
                self.identity.side_effect = [None, RuntimeError(code)]
                with (
                    patch.object(active, 'scan',
                                 side_effect=RuntimeError('CHILD_UNAVAILABLE')) as scan,
                    self.assertRaisesRegex(RuntimeError, f'^{code}$'),
                ):
                    self.observe()
                scan.assert_called_once()

    def test_multiple_windows_block_retry(self):
        self.windows.side_effect = [(1,), (1, 2)]
        with (
            patch.object(active, 'scan',
                         side_effect=RuntimeError('CHILD_UNAVAILABLE')) as scan,
            self.assertRaisesRegex(RuntimeError, 'OPERATOR_REQUIRED_WINDOW_CHANGE'),
        ):
            self.observe()
        scan.assert_called_once()

    def test_identity_failure_after_successful_scan_is_not_retried(self):
        self.identity.side_effect = [None, RuntimeError('CHILD_UNAVAILABLE')]
        with (
            patch.object(active, 'scan', return_value=ready_scan()) as scan,
            self.assertRaisesRegex(RuntimeError, '^CHILD_UNAVAILABLE$'),
        ):
            self.observe()
        scan.assert_called_once()
        self.pause.assert_not_called()
        self.assertEqual(self.diagnostic.stage, Stage.POST_SUBMIT_VERIFY)

    def test_original_deadline_is_not_extended(self):
        self.clock.side_effect = [0, 0, active.TIMEOUT]
        with (
            patch.object(active, 'scan',
                         side_effect=RuntimeError('CHILD_UNAVAILABLE')) as scan,
            self.assertRaisesRegex(RuntimeError, '^AUTHENTICATED_UI_TIMEOUT$'),
        ):
            self.observe()
        scan.assert_called_once()


if __name__ == '__main__':
    unittest.main()
