"""G07-05B-05H-06-05-04 FIX01 TEST_ONLY. Probe acceptance regression.

Use the existing fake Windows host and real temporary AuthFence to verify
trigger timing, cooperative STOP, and cleanup. Do not launch Windows apps.
"""

from contextlib import redirect_stderr, redirect_stdout
from io import StringIO
from unittest import TestCase
from unittest.mock import patch

from guardian import lge_login_test_only as login
from guardian import lge_stop_probe_test_only as probe
from guardian.tests.test_g07_05b05h0604 import RecoveryFixture


class ProbeRecoveryTests(RecoveryFixture):
    """Run the real login CLI with the temporary probe active."""

    recovery_flag = '--recover-multiple-test-only'

    def verify_probe(self, stage, *, submits, pending):
        stop = probe.RecoveryStopProbe(stage)
        with stop.install():
            log = self.exercise(self.lose, self.idle, expected=0)
        self.assertTrue(stop.triggered)
        self.assertEqual(len(self.processes), 2)
        self.assertEqual(len(self.inputs), submits)
        self.assertEqual(len(self.submits), submits)
        self.assertEqual(log.count('STOP_PROBE_TRIGGERED'), 1)
        self.assertIn(f'STAGE={stage}', log)
        self.assertIn('STOPPED NO_KILL NO_RETRY', log)
        self.assertNotIn('RECOVERY_SUCCEEDED', log)
        with login.AuthFence(self.root) as fence:
            self.assertEqual(fence.pending(), pending)

    def test_wait_group_after_relaunch(self):
        self.verify_probe(probe.StopStage.WAIT_GROUP, submits=1, pending=False)

    def test_wait_login_after_relaunch(self):
        self.verify_probe(probe.StopStage.WAIT_LOGIN, submits=1, pending=False)

    def test_wait_main_after_submit_keeps_pending(self):
        def native_wait(_guard, _previous, check):
            check()
            check()
            return 88

        login.wait_new_window.side_effect = native_wait
        self.verify_probe(probe.StopStage.WAIT_MAIN, submits=2, pending=True)

    def test_initial_login_does_not_trigger_probe(self):
        stop = probe.RecoveryStopProbe(probe.StopStage.WAIT_LOGIN)
        with stop.install():
            self.exercise(lambda: self.controllers[0].stop(), expected=0)
        self.assertFalse(stop.triggered)
        self.assertEqual(self.submits, [102])
        self.spawn.assert_called_once()


class ProbeCliTests(TestCase):
    def test_requires_explicit_multiple_mode(self):
        with redirect_stderr(StringIO()), patch.object(login, 'main') as cli:
            with self.assertRaises(SystemExit) as ctx:
                probe.main(['--stop-at-recovery-stage', 'WAIT_LOGIN'])
            self.assertEqual(ctx.exception.code, 2)
            cli.assert_not_called()

    def test_forwards_flags_and_reports_incomplete(self):
        output = StringIO()
        with (
            redirect_stdout(output),
            patch.object(login, 'main', return_value=2) as cli,
        ):
            code = probe.main([
                '--stop-at-recovery-stage', 'WAIT_LOGIN',
                '--recover-multiple-test-only', '--authorize-once',
            ])
        cli.assert_called_once_with(
            ['--recover-multiple-test-only', '--authorize-once'],
        )
        self.assertEqual(code, 2)
        self.assertIn('STOP_PROBE_INCOMPLETE', output.getvalue())
