"""G07-05B-05G-11 TEST_ONLY: діагностика TWS у штатному recovery worker."""

import io
import subprocess
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest.mock import patch

from guardian import native_recovery as native
from guardian import tws_native_recovery as tws
from guardian.auth_state_machine import Observation
from guardian.tests.test_g06_30b10 import FakeJAB, node

BASE = (
    'python', '-m', 'guardian.tws_native_recovery', '--tws', r'C:\Jts\tws.exe',
    '--pid', '42', '--created', '22', '--owner-pid', '12', '--owner-created', '11',
)
CONTEXT = (
    '--test-coexistence', r'C:\Jts\ibgateway.exe', r'D:\LGE\LGE.exe',
    '0', '0', '0', '0',
)
COMMAND = BASE + CONTEXT
DATA = b'DATA_CLICK_ATTEMPTED'
CLOSE = b'CLOSE_CLICK_ATTEMPTED'
DIAG = (
    b'JAB_WORKER_DIAG; TYPE=RuntimeError; CODE=PRIMARY_STATUS_AMBIGUOUS; '
    b'SITE=tws_ready_probe; LINE=23'
)
GATEWAY = (
    'python', '-m', 'guardian.native_recovery', '--worker', *CONTEXT,
)


class WorkerTests(unittest.TestCase):
    @staticmethod
    def invoke(action, context=True):
        stdout, stderr = io.StringIO(), io.StringIO()
        command = COMMAND if context else BASE
        with (
            patch.object(sys, 'argv', list(command[2:])),
            patch.object(tws.os, 'name', 'nt'),
            patch.object(tws, 'worker', side_effect=action) as worker,
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            code = tws.main()
            worker.assert_called_once()
        return code, stdout.getvalue(), stderr.getvalue()

    def test_stable_paper_keeps_original_protocol(self):
        for context in (False, True):
            with self.subTest(context=context):
                api = FakeJAB()
                code, stdout, stderr = self.invoke(
                    lambda _: tws.observe_window(api, api.verify), context,
                )
                self.assertEqual((code, stdout.strip()), (0, 'CONNECTED'))
                self.assertEqual(api.clicks, ['DATA', 'Close'])
                self.assertEqual(api.outstanding, 0)
                self.assertEqual(stderr.splitlines(), [DATA.decode(), CLOSE.decode()])

    def test_primary_failure_reports_reason_and_no_close(self):
        api = FakeJAB('unknown')
        code, stdout, stderr = self.invoke(
            lambda _: tws.observe_window(api, api.verify),
        )
        self.assertEqual(code, 2)
        self.assertIn('CODE=PRIMARY_STATUS_AMBIGUOUS; SITE=tws_ready_probe;', stdout)
        self.assertEqual(stderr.splitlines(), [DATA.decode()])
        self.assertEqual(api.clicks, ['DATA'])
        self.assertEqual(api.outstanding, 0)

    def test_ambiguous_close_reported_without_click(self):
        api = FakeJAB()
        api.dialog.children += (node('push button', 'Close', action=True),)
        api.dialog.childrenCount += 1
        code, stdout, stderr = self.invoke(
            lambda _: tws.observe_window(api, api.verify),
        )
        self.assertEqual(code, 2)
        self.assertIn('CODE=BUTTON_AMBIGUOUS; SITE=tws_ready_probe;', stdout)
        self.assertEqual(stderr.splitlines(), [DATA.decode()])
        self.assertEqual(api.clicks, ['DATA'])
        self.assertEqual(api.outstanding, 0)

    def test_worker_redacts_error_details_and_legacy_is_silent(self):
        for context in (True, False):
            with self.subTest(context=context):
                code, stdout, stderr = self.invoke(
                    RuntimeError('PRIVATE_UI'), context,
                )
                self.assertEqual(code, 2)
                self.assertNotIn('PRIVATE_UI', stdout)
                self.assertEqual(stderr, '')
                if context:
                    self.assertIn('CODE=OTHER', stdout)
                else:
                    self.assertEqual(stdout, '')


class RunnerTests(unittest.TestCase):
    @staticmethod
    def invoke(reply, command=COMMAND):
        output = io.StringIO()
        with (
            patch.object(native.subprocess, 'run', return_value=reply) as runner,
            redirect_stdout(output),
        ):
            try:
                result = native.run_worker(command)
            except RuntimeError as exc:
                result = str(exc)
            runner.assert_called_once_with(
                command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.PIPE if command == COMMAND else subprocess.DEVNULL,
                timeout=60, check=False,
            )
        return result, output.getvalue()

    def test_same_failure_and_counts(self):
        reply = subprocess.CompletedProcess(
            COMMAND, 2, DIAG, DATA + b'\nPRIVATE_UI',
        )
        result, log = self.invoke(reply)
        self.assertEqual(result, 'JAB_WORKER_FAILED')
        self.assertIn('DATA_CLICK_ATTEMPTS=1; CLOSE_CLICK_ATTEMPTS=0', log)
        self.assertIn('CODE=PRIMARY_STATUS_AMBIGUOUS', log)
        self.assertIn('RETURN_CODE=2', log)
        self.assertNotIn('PRIVATE_UI', log)

    def test_all_observations_unchanged_even_without_attempt_markers(self):
        for status in Observation:
            with self.subTest(status=status):
                reply = subprocess.CompletedProcess(
                    COMMAND, 0, status.value.encode('ascii'), b'PRIVATE_UI',
                )
                if status == Observation.PAPER_UI_AUTHENTICATED:
                    result, _log = self.invoke(reply)
                    self.assertEqual(result, 'JAB_WORKER_PROTOCOL')
                else:
                    self.assertEqual(self.invoke(reply), (status, ''))

    def test_unknown_and_multiple_diagnostics_not_forwarded(self):
        for stdout in (
            DIAG + b'\n' + DIAG,
            DIAG + b'; PRIVATE_UI',
            DIAG.replace(b'PRIMARY_STATUS_AMBIGUOUS', b'PRIVATE_UI'),
            b'PRIVATE_UI',
        ):
            with self.subTest(stdout=stdout):
                reply = subprocess.CompletedProcess(
                    COMMAND, 2, stdout, DATA + b'\nPRIVATE_UI\n' + CLOSE,
                )
                result, log = self.invoke(reply)
                self.assertEqual(result, 'JAB_WORKER_FAILED')
                self.assertIn('STATUS=NO_STRUCTURED_DIAG', log)
                self.assertIn('DATA_CLICK_ATTEMPTS=1; CLOSE_CLICK_ATTEMPTS=1', log)
                self.assertNotIn('PRIVATE_UI', log)

    def test_legacy_tws_and_gateway_do_not_accept_tws_diagnostic(self):
        for command, expected in (
            (BASE, ''),
            (GATEWAY, 'JAB_WORKER_DIAG; STATUS=NO_STRUCTURED_DIAG; RETURN_CODE=2\n'),
        ):
            with self.subTest(command=command):
                reply = subprocess.CompletedProcess(command, 2, DIAG, DATA)
                self.assertEqual(
                    self.invoke(reply, command), ('JAB_WORKER_FAILED', expected),
                )

    def test_timeout_does_not_retry(self):
        output = io.StringIO()
        with (
            patch.object(
                native.subprocess, 'run',
                side_effect=subprocess.TimeoutExpired(
                    COMMAND, 60, stderr=DATA + b'\nPRIVATE_UI',
                ),
            ) as runner,
            redirect_stdout(output),
            self.assertRaisesRegex(RuntimeError, '^JAB_WORKER_TIMEOUT$'),
        ):
            native.run_worker(COMMAND)
        runner.assert_called_once()
        log = output.getvalue()
        self.assertIn('DATA_CLICK_ATTEMPTS=1; CLOSE_CLICK_ATTEMPTS=0', log)
        self.assertIn('CODE=JAB_WORKER_TIMEOUT', log)
        self.assertNotIn('PRIVATE_UI', log)

    def test_zero_exit_invalid_protocol_still_denied(self):
        reply = subprocess.CompletedProcess(COMMAND, 0, b'PRIVATE_UI', DATA)
        result, log = self.invoke(reply)
        self.assertEqual(result, 'JAB_WORKER_PROTOCOL')
        self.assertIn('CODE=JAB_WORKER_PROTOCOL', log)
        self.assertNotIn('PRIVATE_UI', log)


if __name__ == '__main__':
    unittest.main()
