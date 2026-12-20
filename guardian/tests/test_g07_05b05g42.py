"""G07-05B-05G-42 TEST_ONLY: діагностика останнього POST_SUBMIT_SCAN."""

import unittest
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian import tws_active_recovery as active
from guardian.auth_state_machine import AuthState
from guardian.recovery_native_session import TWS
from guardian.tests.test_g06_30b10 import FakeJAB
from guardian.tests.test_g07_05b03d3 import session
from guardian.tws_auth_diagnostics import Stage, WorkerDiagnostic, result_fields

MARKERS = ('simulated trading', 'mosaic', 'new window', 'paper log in')
FIELDS = ('SIMULATED_TRADING', 'MOSAIC', 'NEW_WINDOW', 'PAPER_LOG_IN')
PAPER = frozenset(MARKERS[:3])
TIMEOUT = 'AUTHENTICATED_UI_TIMEOUT'


def scan_result(markers, count):
    return nullcontext((1, tuple(range(count)), markers, ()))


class TimeoutProtocolTests(unittest.TestCase):
    def test_all_snapshots_roundtrip(self):
        codes = set()
        for mask in range(16):
            markers = {marker for index, marker in enumerate(MARKERS)
                       if mask & (1 << index)}
            for count in (0, 1, 2):
                for retry in ('NONE', 'JAB_ROOT_TIMEOUT', 'CHILD_UNAVAILABLE'):
                    with self.subTest(mask=mask, count=count, retry=retry):
                        record = WorkerDiagnostic()
                        record.mark(Stage.POST_SUBMIT_SCAN)
                        record.post_submit_snapshot(markers | {'PRIVATE_UI'}, count)
                        if retry != 'NONE':
                            record.post_submit_retry(retry)
                        record.mark(Stage.POST_SUBMIT_WAIT)
                        result = record.failure(RuntimeError(TIMEOUT))
                        self.assertNotEqual(result, 0)
                        self.assertNotIn(result, codes)
                        codes.add(result)
                        fields = result_fields(result)
                        self.assertIn(f'CODE={TIMEOUT};', fields)
                        self.assertIn('LAST_COMPLETE_SCAN=PRESENT', fields)
                        self.assertIn(f'SCAN_RETRY={retry}', fields)
                        for index, field in enumerate(FIELDS):
                            expected = 'YES' if mask & (1 << index) else 'NO'
                            self.assertIn(f'{field}={expected}', fields)
                        value = ('0', '1', '2_PLUS')[count]
                        self.assertIn(f'DATA_REFS={value}', fields)
                        self.assertNotIn('PRIVATE_UI', fields)
        self.assertEqual(len(codes), 144)

    def test_no_completed_scan_and_count_saturation(self):
        record = WorkerDiagnostic()
        record.mark(Stage.POST_SUBMIT_WAIT)
        for retry in ('NONE', 'JAB_ROOT_TIMEOUT', 'CHILD_UNAVAILABLE'):
            with self.subTest(retry=retry):
                if retry != 'NONE':
                    record.post_submit_retry(retry)
                fields = result_fields(record.failure(RuntimeError(TIMEOUT)))
                self.assertIn('LAST_COMPLETE_SCAN=NONE', fields)
                self.assertIn(f'SCAN_RETRY={retry}', fields)
                self.assertNotIn('DATA_REFS=', fields)
        record.post_submit_snapshot(PAPER, 20000)
        self.assertIn('DATA_REFS=2_PLUS', result_fields(
            record.failure(RuntimeError(TIMEOUT)),
        ))

    def test_legacy_and_other_codes_are_unchanged(self):
        self.assertEqual(result_fields(2248),
                         'STAGE=POST_SUBMIT_WAIT; CODE=AUTHENTICATED_UI_TIMEOUT; '
                         'RETURN_CODE=2248')
        record = WorkerDiagnostic()
        record.post_submit_snapshot(PAPER, 0)
        record.mark(Stage.POST_SUBMIT_SCAN)
        self.assertEqual(record.failure(RuntimeError('CHILD_UNAVAILABLE')), 2033)
        self.assertNotIn('LAST_COMPLETE_SCAN', result_fields(2033))
        record.mark(Stage.POST_SUBMIT_VERIFY)
        self.assertNotIn('LAST_COMPLETE_SCAN', result_fields(
            record.failure(RuntimeError('IDENTITY_CHANGED')),
        ))
        self.assertIn('CODE=UNCLASSIFIED_EXIT;', result_fields(3147))


class ObserverDiagnosticTests(unittest.TestCase):
    def observe(self, scans, *, coexistence=True):
        bridge = FakeJAB()
        identity = Mock()
        clock = Mock(side_effect=[0, *range(len(scans)), active.TIMEOUT])
        windows = Mock(return_value=(1,))
        pause = Mock()

        def worker(_args, *, diagnostic=None):
            return active.await_authenticated_ui(
                bridge, 42, identity, diagnostic=diagnostic,
                retry_scan_error=coexistence,
            )

        with (
            patch.object(active, 'worker', side_effect=worker),
            patch.object(active, 'scan', side_effect=scans) as scan,
            patch.object(active, 'target_windows', windows),
            patch.object(active, 'time', SimpleNamespace(monotonic=clock, sleep=pause)),
        ):
            args = SimpleNamespace(
                test_coexistence=['fixture'] if coexistence else None,
            )
            result = active.worker_status(args)
        self.assertEqual(bridge.clicks, [])
        self.assertEqual(bridge.outstanding, 0)
        return result, scan.call_count, pause.call_count, identity.call_count

    def test_reports_missing_marker_with_unique_data(self):
        result, scans, pauses, _ = self.observe([scan_result(PAPER - {'mosaic'}, 1)])
        fields = result_fields(result)
        self.assertIn(f'CODE={TIMEOUT};', fields)
        self.assertIn('MOSAIC=NO', fields)
        self.assertIn('DATA_REFS=1', fields)
        self.assertEqual((scans, pauses), (1, 1))

    def test_reports_data_missing_and_ambiguous(self):
        for count, category in ((0, '0'), (2, '2_PLUS')):
            with self.subTest(count=count):
                result, scans, pauses, _ = self.observe([scan_result(PAPER, count)])
                fields = result_fields(result)
                self.assertIn(f'CODE={TIMEOUT};', fields)
                for field in FIELDS[:3]:
                    self.assertIn(f'{field}=YES', fields)
                self.assertIn('PAPER_LOG_IN=NO', fields)
                self.assertIn(f'DATA_REFS={category}', fields)
                self.assertEqual((scans, pauses), (1, 1))

    def test_latest_complete_snapshot_and_shared_retry(self):
        result, scans, pauses, _ = self.observe([
            scan_result(PAPER - {'mosaic'}, 1),
            RuntimeError('CHILD_UNAVAILABLE'),
            scan_result(PAPER, 0),
        ])
        fields = result_fields(result)
        self.assertIn('MOSAIC=YES', fields)
        self.assertIn('DATA_REFS=0', fields)
        self.assertIn('SCAN_RETRY=CHILD_UNAVAILABLE', fields)
        self.assertEqual((scans, pauses), (3, 3))

    def test_no_complete_scan_after_retry(self):
        result, scans, pauses, _ = self.observe([RuntimeError('JAB_ROOT_TIMEOUT')])
        fields = result_fields(result)
        self.assertIn('LAST_COMPLETE_SCAN=NONE', fields)
        self.assertIn('SCAN_RETRY=JAB_ROOT_TIMEOUT', fields)
        self.assertEqual((scans, pauses), (1, 1))

    def test_success_and_legacy_timeout_unchanged(self):
        result, scans, pauses, identities = self.observe([scan_result(PAPER, 1)])
        self.assertEqual((result, scans, pauses, identities), (0, 1, 0, 2))
        result, scans, pauses, _ = self.observe(
            [scan_result(PAPER, 0)], coexistence=False,
        )
        self.assertEqual((result, scans, pauses), (2, 1, 1))

    def test_diagnostic_timeout_remains_pending_and_no_retry(self):
        record = WorkerDiagnostic()
        record.post_submit_snapshot(PAPER, 0)
        record.mark(Stage.POST_SUBMIT_WAIT)
        with session(TWS) as (model, _permission, fence, step):
            model.worker_result = record.failure(RuntimeError(TIMEOUT))
            step(0)
            step(1)
            self.assertEqual(step(2).auth, AuthState.OPERATOR_REQUIRED)
            self.assertTrue(fence.pending())
            self.assertEqual(step(100).auth, AuthState.OPERATOR_REQUIRED)
            self.assertEqual((model.launches, model.submissions), (1, 1))
            self.assertTrue(fence.pending())


if __name__ == '__main__':
    unittest.main()
