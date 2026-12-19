"""G07-05B-05G-14 TEST_ONLY: один повтор читання після Submit TWS."""

import ctypes as c
import io
import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

from guardian import tws_active_recovery as active
from guardian.tests.test_g06_30b10 import FakeJAB
from guardian.tws_auth_diagnostics import Stage, WorkerDiagnostic, result_fields

MARKERS = frozenset({'simulated trading', 'mosaic', 'new window'})


def ready_scan(markers=MARKERS):
    return nullcontext((1, (3,), markers, ()))


class PostSubmitTests(unittest.TestCase):
    def setUp(self):
        self.bridge = FakeJAB()
        self.identity = Mock()
        self.diagnostic = WorkerDiagnostic()
        self.windows = Mock(return_value=(1,))
        self.pause = Mock()
        self.clock = Mock(return_value=0)
        for name, value in (
            ('target_windows', self.windows),
            ('time', SimpleNamespace(monotonic=self.clock, sleep=self.pause)),
        ):
            context = patch.object(active, name, value)
            context.start()
            self.addCleanup(context.stop)

    def observe(self, *, retry=True):
        try:
            return active.await_authenticated_ui(
                self.bridge, 42, self.identity, diagnostic=self.diagnostic,
                retry_scan_error=retry,
            )
        finally:
            self.assertEqual(self.bridge.clicks, [])
            self.assertEqual(self.bridge.outstanding, 0)

    def test_real_scan_retries_root_once_then_reads_paper(self):
        original = self.bridge.root
        attempts = 0

        def read_root(hwnd):
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise RuntimeError('JAB_ROOT_TIMEOUT')
            return original(hwnd)

        with patch.object(self.bridge, 'root', side_effect=read_root) as root:
            self.assertEqual(self.observe(), 0)
        self.assertEqual(root.call_args_list, [call(1), call(1)])
        self.assertEqual(self.identity.call_count, 3)
        self.assertEqual(self.windows.call_args_list, [call(42)] * 3)
        self.pause.assert_called_once_with(0.5)
        self.assertEqual(self.diagnostic.stage, Stage.POST_SUBMIT_VERIFY)

    def test_new_single_hwnd_same_identity_between_attempts(self):
        self.windows.side_effect = [(1,), (2,), (2,)]
        with patch.object(active, 'scan', side_effect=[
            RuntimeError('JAB_ROOT_TIMEOUT'), ready_scan(),
        ]) as scan:
            self.assertEqual(self.observe(), 0)
        self.assertEqual(scan.call_args_list, [
            call(self.bridge, 1, 'data'), call(self.bridge, 2, 'data'),
        ])
        self.assertEqual(self.identity.call_count, 3)

    def test_second_root_timeout_blocks(self):
        with (
            patch.object(active, 'scan',
                         side_effect=RuntimeError('JAB_ROOT_TIMEOUT')) as scan,
            self.assertRaisesRegex(RuntimeError, '^JAB_ROOT_TIMEOUT$'),
        ):
            self.observe()
        self.assertEqual(scan.call_count, 2)
        self.pause.assert_called_once_with(0.5)
        self.assertEqual(self.diagnostic.stage, Stage.POST_SUBMIT_SCAN)

    def test_legacy_root_timeout_not_retried(self):
        with (
            patch.object(active, 'scan',
                         side_effect=RuntimeError('JAB_ROOT_TIMEOUT')) as scan,
            self.assertRaisesRegex(RuntimeError, '^JAB_ROOT_TIMEOUT$'),
        ):
            self.observe(retry=False)
        scan.assert_called_once()
        self.pause.assert_not_called()

    def test_other_errors_never_retried(self):
        for fault in (
            RuntimeError('CONTEXT_INFO_FAILED'), RuntimeError('JAB_QUIT'),
            RuntimeError('CHILD_UNAVAILABLE', 'PRIVATE_UI'),
            RuntimeError('JAB_ROOT_TIMEOUT', 'PRIVATE_UI'),
            OSError('JAB_ROOT_TIMEOUT'),
        ):
            with self.subTest(fault=fault), patch.object(
                active, 'scan', side_effect=fault,
            ) as scan:
                with self.assertRaises(type(fault)):
                    self.observe()
                scan.assert_called_once()
        self.pause.assert_not_called()

    def test_identity_or_fence_changed_after_timeout_blocks(self):
        for code in ('IDENTITY_CHANGED', 'FENCE_PENDING_REQUIRED'):
            with self.subTest(code=code):
                self.identity.side_effect = [None, RuntimeError(code)]
                with (
                    patch.object(active, 'scan',
                                 side_effect=RuntimeError('JAB_ROOT_TIMEOUT')) as scan,
                    self.assertRaisesRegex(RuntimeError, code),
                ):
                    self.observe()
                scan.assert_called_once()

    def test_no_retry_if_identity_check_itself_fails(self):
        self.identity.side_effect = RuntimeError('JAB_ROOT_TIMEOUT')
        with (
            patch.object(active, 'scan') as scan,
            self.assertRaisesRegex(RuntimeError, '^JAB_ROOT_TIMEOUT$'),
        ):
            self.observe()
        scan.assert_not_called()
        self.pause.assert_not_called()

    def test_missing_or_multiple_windows_after_timeout_blocks(self):
        for windows in ((), (1, 2)):
            with self.subTest(windows=windows):
                self.windows.side_effect = [(1,), windows]
                with (
                    patch.object(active, 'scan',
                                 side_effect=RuntimeError('JAB_ROOT_TIMEOUT')) as scan,
                    self.assertRaisesRegex(
                        RuntimeError, 'OPERATOR_REQUIRED_WINDOW_CHANGE',
                    ),
                ):
                    self.observe()
                scan.assert_called_once()

    def test_window_change_after_successful_scan_still_blocks(self):
        self.windows.side_effect = [(1,), (2,)]
        with (
            patch.object(active, 'scan', return_value=ready_scan()) as scan,
            self.assertRaisesRegex(RuntimeError, 'WINDOW_CONTEXT_CHANGED'),
        ):
            self.observe()
        scan.assert_called_once()
        self.pause.assert_not_called()

    def test_non_ready_scan_does_not_reset_retry_limit(self):
        with (
            patch.object(active, 'scan', side_effect=[
                RuntimeError('JAB_ROOT_TIMEOUT'), ready_scan(frozenset()),
                RuntimeError('JAB_ROOT_TIMEOUT'),
            ]) as scan,
            self.assertRaisesRegex(RuntimeError, '^JAB_ROOT_TIMEOUT$'),
        ):
            self.observe()
        self.assertEqual(scan.call_count, 3)
        self.assertEqual(self.pause.call_count, 2)

    def test_original_deadline_not_renewed(self):
        self.clock.side_effect = [0, 0, active.TIMEOUT]
        with (
            patch.object(active, 'scan',
                         side_effect=RuntimeError('JAB_ROOT_TIMEOUT')) as scan,
            self.assertRaisesRegex(RuntimeError, '^AUTHENTICATED_UI_TIMEOUT$'),
        ):
            self.observe()
        scan.assert_called_once()


class WorkerTests(unittest.TestCase):
    @staticmethod
    def args(context):
        return SimpleNamespace(
            owner=123, worker=456, tws='tws.exe', gateway='ibgateway.exe',
            lge='LGE.exe', pid=777, owner_created=1, created=2,
            test_coexistence=['fixture'] if context else None,
        )

    @staticmethod
    def in_job(_process, _job, member):
        c.cast(member, c.POINTER(active.BOOL)).contents.value = 1
        return True

    def execute_worker(self, context, submit_error=None, *,
                       scan_error='JAB_ROOT_TIMEOUT'):
        args = self.args(context)
        owner = SimpleNamespace(sid=b'sid', session_id=1, created=1)
        target = SimpleNamespace(created=2)
        guard = Mock(owner=owner, target=target)
        identity_api = Mock()
        identity_api.read.return_value = owner
        bridge = Mock()
        with (
            patch.dict('sys.modules', {'msvcrt': Mock()}),
            patch.object(active.os, 'getppid', return_value=123),
            patch.object(active, 'WindowsIdentityAPI', return_value=identity_api),
            patch.object(active, 'WindowsBackend'),
            patch.object(active, 'IdentityGuard', return_value=guard),
            patch.object(active, 'JobAPI', return_value=Mock(in_job=self.in_job)),
            patch.object(active, 'PendingReader') as fence,
            patch.object(active, 'worker_context', return_value=None),
            patch.object(active, 'verify_target', return_value=target),
            patch.object(active, 'target_windows', return_value=(1,)),
            patch.object(active, 'PaperJAB', return_value=bridge),
            patch.object(active.os, 'set_handle_inheritable', create=True),
            patch.object(active.os, 'O_BINARY', 0, create=True),
            patch.object(active.os, 'fdopen', return_value=nullcontext(io.BytesIO())),
            patch.object(active, 'receive_frame'),
            patch.object(active, 'submit_form', side_effect=submit_error) as submit,
            patch.object(active, 'scan', side_effect=[
                RuntimeError(scan_error), ready_scan(),
            ]) as scan,
            patch.object(active.time, 'sleep') as pause,
        ):
            result = active.worker_status(args)
            submit.assert_called_once()
            fence.return_value.accept_dispatch.assert_called_once()
            bridge.click.assert_not_called()
        return result, scan.call_count, pause.call_count

    def test_only_test_coexistence_retries_without_second_submit(self):
        for code in ('JAB_ROOT_TIMEOUT', 'CHILD_UNAVAILABLE'):
            with self.subTest(code=code):
                self.assertEqual(
                    self.execute_worker(True, scan_error=code), (0, 2, 1),
                )
                self.assertEqual(
                    self.execute_worker(False, scan_error=code), (2, 1, 0),
                )

    def test_pre_submit_timeout_never_reaches_observation(self):
        for code in ('JAB_ROOT_TIMEOUT', 'CHILD_UNAVAILABLE'):
            with self.subTest(code=code):
                result, scans, pauses = self.execute_worker(True, RuntimeError(code))
                self.assertIn(f'CODE={code}', result_fields(result))
                self.assertEqual((scans, pauses), (0, 0))


if __name__ == '__main__':
    unittest.main()
