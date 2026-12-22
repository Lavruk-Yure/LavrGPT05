"""G07-05B-05H-06-05-02 TEST_ONLY. Multi-recovery through the login CLI.

Use the H06-04 simulated Windows host, a real temporary AuthFence and a
shared monotonic test clock. Verify delays, identity checks, STOP, limits
and the RAM store across multiple generations. No real launches or TCP.
"""

from dataclasses import replace

from guardian import lge_login_test_only as login
from guardian.tests.test_g07_05b05h0604 import RecoveryFixture


class RepeatedRecoveryTests(RecoveryFixture):
    """Run one monitored login followed by zero or more recovered groups."""

    recovery_flag = '--recover-multiple-test-only'

    def setUp(self):
        super().setUp()
        self.launch_times = []

    def start(self, command, *, cwd, shell, creationflags):
        self.launch_times.append(self.now)
        return super().start(
            command, cwd=cwd, shell=shell, creationflags=creationflags,
        )

    def crash(self):
        self.lose(1)

    def verify_wipe(self):
        self.assertFalse(any(self.buffer))

    def test_three_recoveries_and_latched_fourth_loss(self):
        log = self.exercise(
            self.lose, self.idle,
            self.crash, *[self.idle] * 3,
            self.lose, *[self.idle] * 6,
            self.crash, self.idle, self.verify_wipe, self.idle,
        )
        self.assertEqual(self.launch_times, [0, 20, 60, 130])
        self.assertEqual(self.inputs, [102, 202, 302, 402])
        self.assertEqual(self.submits, self.inputs)
        self.assertEqual(log.count('TEST_ONLY RECOVERY_ATTEMPT'), 3)
        self.assertEqual(log.count('TEST_ONLY RECOVERY_SUCCEEDED'), 3)
        self.assertEqual(log.count('TEST_ONLY RECOVERY_LIMIT_REACHED'), 1)
        self.assertEqual(log.count('PASSWORD_CLEARED SESSION_BLOCKED'), 1)
        self.assertEqual(log.count('AUTHENTICATED_UI FENCE_CLEAR'), 4)
        self.assertIn('STOPPED NO_KILL', log)
        self.assertEqual(len({id(c.guard) for c in self.controllers}), 4)
        self.assertEqual(len({id(c.permit) for c in self.controllers}), 1)
        self.assertEqual(len({id(c.cancel) for c in self.controllers}), 1)
        with login.AuthFence(self.root) as fence:
            self.assertFalse(fence.pending())

    def test_tws_reuses_password_on_two_crashes(self):
        self.broker = replace(self.broker, executable=r'c:\lab\tws.exe')
        log = self.exercise(self.crash, self.idle, self.crash, *[self.idle] * 3)
        self.assertEqual(self.submits, [102, 202, 302])
        self.assertIn('RECOVERY_ATTEMPT 2/3 RAM_ONLY', log)
        self.assertEqual(log.count('TEST_ONLY MONITORING'), 3)

    def test_stable_group_resets_backoff_without_status_changes(self):
        log = self.exercise(
            self.lose, self.idle, *[self.idle] * 90, self.lose, self.idle,
        )
        self.assertEqual(self.launch_times, [0, 20, 940])
        self.assertEqual(log.count('RECOVERY_ATTEMPT 1/3 RAM_ONLY'), 2)

    def test_rolling_window_reopens_without_resetting_delay(self):
        log = self.exercise(
            self.lose, self.idle,
            self.lose, *[self.idle] * 3,
            self.lose, *[self.idle] * 6,
            *[self.idle] * 77, self.lose, *[self.idle] * 6,
        )
        self.assertEqual(self.launch_times, [0, 20, 60, 130, 970])
        self.assertEqual(log.count('RECOVERY_SUCCEEDED'), 4)
        self.assertNotIn('RECOVERY_LIMIT_REACHED', log)

    def test_ctrl_c_during_second_delay(self):
        log = self.exercise(self.lose, self.idle, self.lose, self.idle)
        self.assertIn('RECOVERY_WAIT REMAINING=20.0s', log)
        self.assertEqual(self.submits, [102, 202])
        self.assertIn('STOPPED NO_KILL NO_RETRY', log)

    def test_stop_at_second_deadline(self):
        def stop():
            self.controllers[0].stop()

        log = self.exercise(
            self.lose, self.idle, self.lose, self.idle, self.idle, stop, expected=0,
        )
        self.assertEqual(self.launch_times, [0, 20])
        self.assertIn('STOPPED NO_KILL', log)

    def test_broker_replaced_with_same_pid(self):
        def swap():
            self.broker = replace(self.broker, created=95)

        log = self.exercise(self.lose, self.idle, self.lose, swap, self.verify_wipe)
        self.assertIn('BROKER_UNVERIFIED', log)
        self.assertEqual(self.submits, [102, 202])

    def test_listener_loss_latches_even_after_return(self):
        log = self.exercise(
            self.lose, self.idle, self.lose, self.owners.clear, self.verify_wipe,
            lambda: self.owners.add(91), self.idle, self.idle,
        )
        self.assertEqual(self.launch_times, [0, 20])
        self.assertIn('BROKER_UNVERIFIED', log)

    def test_foreign_group_revokes_password_during_wait(self):
        log = self.exercise(
            self.lose, self.idle, self.lose, self.idle,
            lambda: self.pair(701), self.verify_wipe, self.lose, self.idle,
        )
        self.assertIn('UNOWNED_GROUP', log)
        self.assertEqual(self.inputs, [102, 202])

    def test_fence_armed_during_delay_stays_pending(self):
        log = self.exercise(
            self.lose, self.idle, self.lose, lambda: self.fence.arm(),
            self.verify_wipe, self.idle, self.idle,
        )
        self.assertIn('OPERATOR_REQUIRED', log)
        self.assertEqual(self.submits, [102, 202])
        with login.AuthFence(self.root) as fence:
            self.assertTrue(fence.pending())

    def test_unknown_second_submit_ends_run(self):
        def fail():
            self.fail_submit = True

        log = self.exercise(
            self.lose, self.idle, self.lose, self.idle, self.idle, fail, expected=2,
        )
        self.assertEqual(self.launch_times, [0, 20, 60])
        self.assertEqual(self.submits, [102, 202, 302])
        self.assertEqual(log.count('RECOVERY_SUCCEEDED'), 1)
        with login.AuthFence(self.root) as fence:
            self.assertTrue(fence.pending())

    def test_suspended_parent_prevents_dispatch(self):
        log = self.exercise(lambda: self.rows.clear(), self.idle, self.idle)
        self.assertIn('PARENT_EXIT_UNVERIFIED', log)
        self.assertEqual(self.launch_times, [0])

    def test_fresh_inventory_before_dispatch(self):
        def race():
            make = self.factory.side_effect

            def inject(*args, **kwargs):
                controller = make(*args, **kwargs)
                self.pair(501)
                return controller

            self.factory.side_effect = inject

        log = self.exercise(self.lose, race, expected=2)
        self.assertNotIn('RECOVERY_ATTEMPT', log)
        self.assertEqual(self.inputs, [102])

    def test_launch_failure_does_not_consume_another_attempt(self):
        def fail():
            self.spawn.side_effect = OSError(self.marker)

        log = self.exercise(self.lose, fail, expected=2)
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(log.count('RECOVERY_ATTEMPT'), 1)
        self.assertEqual(self.inputs, [102])

    def test_mutually_exclusive_modes(self):
        log = self.exercise(expected=2, extra=('--recover-once-test-only',))
        self.assertIn('RECOVERY_MODE_CONFLICT', log)
        self.prompt.assert_not_called()
        self.spawn.assert_not_called()

    def test_requires_retention(self):
        self.exercise(omit='--retain-password-for-run', expected=2)
        self.prompt.assert_not_called()
        self.spawn.assert_not_called()

    def test_requires_monitor(self):
        self.exercise(omit='--monitor-test-only', expected=2)
        self.prompt.assert_not_called()
        self.spawn.assert_not_called()

    def test_requires_explicit_authorization(self):
        self.exercise(omit='--authorize-once', expected=2)
        self.prompt.assert_not_called()
        self.spawn.assert_not_called()
