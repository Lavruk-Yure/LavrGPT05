"""G07-05B-05H-06-05-03 TEST_ONLY. Recovery loop guard regression.

Replay the Windows inventory and real temporary AuthFence in a fake clock
RUN. Check the rolling limit boundary, terminal blocks, and changes between
preflight and dispatch. No native process launch or broker requests.
"""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import Mock

from guardian.lge_monitor_test_only import Observation, State
from guardian.lge_passive_session_test_only import SessionState
from guardian.lge_recovery_timer_test_only import RecoveryTimer, TimerState
from guardian.tests.test_g07_05b05h0604 import RecoveryFixture


class WindowBoundaryTests(TestCase):
    """A claim expires at 900 seconds, but a latched block never expires."""

    def exercise_boundary(self, when):
        now = 0.0
        timer = RecoveryTimer(clock=lambda: now)
        timer.authenticated()
        for delay in (10, 30, 60):
            timer.tick(SessionState.RESTART_WAIT)
            now += delay
            self.assertEqual(
                timer.tick(SessionState.RECOVERY_REQUIRED, claim=True).state,
                TimerState.CLAIMED,
            )
            timer.authenticated()

        # Claims were at 10, 40 and 100. The fourth loss starts at 850.
        now = 850
        timer.tick(SessionState.RESTART_WAIT)
        now = when
        result = timer.tick(SessionState.RECOVERY_REQUIRED, claim=True)
        return timer, result

    def test_one_tick_before_expiry_latches(self):
        timer, result = self.exercise_boundary(909.999)
        self.assertEqual(result.state, TimerState.RECOVERY_LIMIT_REACHED)
        self.assertEqual(result.attempts_in_window, 3)
        with self.assertRaises(RuntimeError):
            timer.authenticated()

    def test_exact_expiry_permits_new_claim(self):
        _, result = self.exercise_boundary(910.0)
        self.assertEqual(result.state, TimerState.CLAIMED)
        self.assertEqual(result.attempts_in_window, 3)
        self.assertEqual(result.consecutive_attempts, 4)


class RecoveryGuardTests(RecoveryFixture):
    """Faults after the initial login cannot start an unauthorized generation."""

    recovery_flag = "--recover-multiple-test-only"

    def verify_wipe(self):
        self.assertFalse(any(self.buffer))

    def inject_after_preflight(self, effect):
        make = self.factory.side_effect

        def inject(*args, **kwargs):
            ctl = make(*args, **kwargs)
            previous = kwargs["previous"]
            poll = previous.monitor.poll

            def late_poll():
                result = poll()
                return effect(result)

            previous.monitor.poll = Mock(side_effect=late_poll)
            return ctl

        self.factory.side_effect = inject

    def test_old_loss_must_still_be_confirmed_before_launch(self):
        def race():
            self.inject_after_preflight(
                lambda _: Observation(State.UNKNOWN, reason="UNSTABLE_INVENTORY"),
            )

        log = self.exercise(self.lose, race, expected=2)
        self.assertIn("LAUNCH_DENIED", log)
        self.assertNotIn("RECOVERY_ATTEMPT", log)
        self.assertEqual(self.submits, [102])
        self.spawn.assert_called_once()

    def test_broker_disappears_during_last_loss_check(self):
        def race():
            def lose_broker(result):
                self.owners.clear()
                return result

            self.inject_after_preflight(lose_broker)

        log = self.exercise(self.lose, race, expected=2)
        self.assertIn("LAUNCH_DENIED", log)
        self.assertNotIn("RECOVERY_ATTEMPT", log)
        self.assertEqual(self.submits, [102])
        self.spawn.assert_called_once()

    def test_fence_armed_during_last_loss_check(self):
        def race():
            def arm(result):
                self.fence.arm()
                return result

            self.inject_after_preflight(arm)

        log = self.exercise(self.lose, race, expected=2)
        self.assertIn("PENDING OPERATOR_REQUIRED", log)
        self.assertNotIn("RECOVERY_ATTEMPT", log)
        self.assertEqual(self.submits, [102])
        self.spawn.assert_called_once()

    def test_stop_during_last_loss_check(self):
        def race():
            def stop(result):
                self.controllers[0].stop()
                return result

            self.inject_after_preflight(stop)

        log = self.exercise(self.lose, race, expected=0)
        self.assertIn("STOPPED NO_KILL NO_RETRY", log)
        self.assertNotIn("RECOVERY_ATTEMPT", log)
        self.spawn.assert_called_once()

    def test_foreign_path_snapshot_blocks_before_disappearance(self):
        def foreign_path():
            self.rows.append(
                replace(self.rows[0], pid=701, executable=r"c:\foreign\lge.exe")
            )

        log = self.exercise(
            foreign_path, self.verify_wipe, self.lose, self.idle, self.idle
        )
        self.assertIn("REASON=INVENTORY_CONFLICT", log)
        self.assertIn("PASSWORD_CLEARED SESSION_BLOCKED", log)
        self.spawn.assert_called_once()

    def test_conflict_after_loss_blocks_even_if_inventory_clears(self):
        def ambiguous():
            self.pair(701)
            self.rows.append(replace(self.rows[0], pid=703))

        log = self.exercise(
            self.lose,
            self.idle,
            self.lose,
            self.idle,
            ambiguous,
            self.verify_wipe,
            self.lose,
            self.idle,
            self.idle,
        )
        self.assertIn("REASON=INVENTORY_CONFLICT", log)
        self.assertEqual(self.submits, [102, 202])

    def test_transient_conflict_in_healthy_group_can_resolve(self):
        def glitch():
            monitor = self.controllers[0].monitor
            poll = monitor.poll
            monitor.poll = Mock(
                side_effect=[
                    Observation(State.CONFLICT, reason="CHECK_FAILED"),
                    poll(),
                    poll(),
                    poll(),
                ],
            )

        def recover_inventory():
            monitor = self.controllers[0].monitor
            del monitor.poll

        log = self.exercise(glitch, recover_inventory, self.lose, self.idle)
        self.assertNotIn("PASSWORD_CLEARED SESSION_BLOCKED", log)
        self.assertEqual(self.submits, [102, 202])

    def test_broker_block_stays_visible_after_return(self):
        log = self.exercise(
            self.owners.clear,
            self.verify_wipe,
            lambda: self.owners.add(91),
            self.lose,
            self.idle,
            self.idle,
        )
        self.assertIn("REASON=BROKER_UNVERIFIED NO_RELAUNCH", log)
        self.assertEqual(log.count("PASSWORD_CLEARED SESSION_BLOCKED"), 1)
        self.spawn.assert_called_once()

    def test_limit_stays_blocked_after_window_passes(self):
        log = self.exercise(
            self.lose,
            self.idle,
            self.lose,
            *[self.idle] * 3,
            self.lose,
            *[self.idle] * 6,
            self.lose,
            self.idle,
            self.verify_wipe,
            *[self.idle] * 92,
        )
        self.assertIn("REASON=RECOVERY_LIMIT_REACHED NO_RELAUNCH", log)
        self.assertEqual(log.count("TEST_ONLY RECOVERY_ATTEMPT"), 3)
        self.assertEqual(log.count("PASSWORD_CLEARED SESSION_BLOCKED"), 1)
        self.assertEqual(self.submits, [102, 202, 302, 402])
