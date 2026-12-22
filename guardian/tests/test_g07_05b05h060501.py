"""guardian.tests.test_g07_05b05h060501, G07-05B-05H-06-05-01 TEST_ONLY.

Replay observations on a synthetic monotonic clock. Check delay boundaries,
claim counts, stable reset, STOP, and interaction with the real passive loss
detector. No process dispatch, broker calls, credentials or real sleeps.
"""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian.lge_monitor_test_only import LgeMonitor
from guardian.lge_passive_session_test_only import PassiveSession, SessionState
from guardian.lge_recovery_timer_test_only import RecoveryTimer, TimerState


class RecoveryTimerTests(unittest.TestCase):
    """One synthetic RUN per case, starting at monotonic zero."""

    def setUp(self):
        self.now = 0.0
        self.timer = RecoveryTimer(clock=lambda: self.now)
        self.timer.authenticated()

    def observe(self, after, state, *, claim=False):
        self.now += after
        return self.timer.tick(state, claim=claim)

    def recover(self, delay):
        """Simulate an absence, a single claim, and a successful login."""
        self.observe(0, SessionState.RESTART_WAIT)
        result = self.observe(delay, SessionState.RECOVERY_REQUIRED, claim=True)
        self.assertEqual(result.state, TimerState.CLAIMED)
        self.timer.authenticated()
        return result

    def three_recoveries(self):
        for delay in (10, 30, 60):
            self.recover(delay)

    def test_no_claim_before_authentication(self):
        timer = RecoveryTimer(clock=lambda: self.now)
        result = timer.tick(SessionState.RECOVERY_REQUIRED, claim=True)
        self.assertEqual(result.state, TimerState.AWAITING_AUTH)
        self.assertEqual(result.attempts_in_window, 0)

    def test_exact_delays_and_no_charge_for_polling(self):
        for number, delay in enumerate((10, 30, 60), start=1):
            with self.subTest(number=number):
                waiting = self.observe(0, SessionState.RESTART_WAIT)
                self.assertEqual(waiting.remaining, delay)
                early = self.observe(
                    delay - 0.125, SessionState.RECOVERY_REQUIRED, claim=True,
                )
                self.assertEqual(early.state, TimerState.WAITING)
                self.assertEqual(early.remaining, 0.125)
                due = self.observe(0.125, SessionState.RECOVERY_REQUIRED)
                self.assertEqual(due.state, TimerState.DUE)
                self.assertEqual(due.attempts_in_window, number - 1)
                self.assertEqual(self.observe(0, SessionState.RECOVERY_REQUIRED), due)
                used = self.observe(0, SessionState.RECOVERY_REQUIRED, claim=True)
                self.assertEqual(used.state, TimerState.CLAIMED)
                self.assertEqual(used.attempts_in_window, number)
                self.assertEqual(used.consecutive_attempts, number)
                self.timer.authenticated()

    def test_restart_wait_alone_cannot_authorize(self):
        self.observe(0, SessionState.RESTART_WAIT)
        result = self.observe(60, SessionState.RESTART_WAIT, claim=True)
        self.assertEqual(result.state, TimerState.WAITING)
        self.assertEqual(result.attempts_in_window, 0)

    def test_loss_without_grace_starts_full_delay(self):
        result = self.observe(100, SessionState.RECOVERY_REQUIRED, claim=True)
        self.assertEqual(result.state, TimerState.WAITING)
        self.assertEqual(result.remaining, 10)

    def test_claim_consumed_once_even_after_launch_failure(self):
        self.observe(0, SessionState.RESTART_WAIT)
        self.observe(10, SessionState.RECOVERY_REQUIRED, claim=True)
        for state in (SessionState.RECOVERY_REQUIRED, SessionState.MONITORING,
                      SessionState.RECOVERY_REQUIRED):
            result = self.observe(60, state, claim=True)
            self.assertEqual(result.state, TimerState.AWAITING_AUTH)
            self.assertEqual(result.attempts_in_window, 1)

    def test_duplicate_login_cannot_reset_counters(self):
        self.recover(10)
        with self.assertRaises(RuntimeError):
            self.timer.authenticated()
        self.assertEqual(self.observe(0, SessionState.RESTART_WAIT).remaining, 30)

    def test_fourth_loss_latches_limit_until_new_run(self):
        self.three_recoveries()
        self.observe(0, SessionState.RESTART_WAIT)
        for elapsed in (10, 900, 1800):
            result = self.observe(elapsed, SessionState.RECOVERY_REQUIRED, claim=True)
            self.assertEqual(result.state, TimerState.RECOVERY_LIMIT_REACHED)
            self.assertEqual(result.consecutive_attempts, 3)
        with self.assertRaises(RuntimeError):
            self.timer.authenticated()
        fresh = RecoveryTimer(clock=lambda: self.now)
        fresh.authenticated()
        first = fresh.tick(SessionState.RESTART_WAIT)
        self.assertEqual(first.remaining, 10)
        self.assertEqual(first.attempts_in_window, 0)

    def test_oldest_claim_expires_exactly_at_window_boundary(self):
        self.three_recoveries()  # Claims at 10, 40 and 100.
        before = self.observe(809.875, SessionState.MONITORING)
        self.assertEqual(before.attempts_in_window, 3)
        boundary = self.observe(0.125, SessionState.RESTART_WAIT)
        self.assertEqual(boundary.attempts_in_window, 2)
        self.assertEqual(boundary.remaining, 60)
        result = self.observe(60, SessionState.RECOVERY_REQUIRED, claim=True)
        self.assertEqual(result.state, TimerState.CLAIMED)
        self.assertEqual(result.attempts_in_window, 2)

    def test_window_uses_dispatch_instead_of_first_due(self):
        self.observe(0, SessionState.RESTART_WAIT)
        self.observe(10, SessionState.RECOVERY_REQUIRED)
        self.observe(50, SessionState.RECOVERY_REQUIRED, claim=True)
        self.timer.authenticated()
        self.assertEqual(self.observe(850, SessionState.UNKNOWN).attempts_in_window, 1)
        self.assertEqual(self.observe(50, SessionState.UNKNOWN).attempts_in_window, 0)

    def test_stable_reset_includes_verified_auxiliary_activity(self):
        self.recover(10)
        self.observe(0, SessionState.MONITORING)
        before = self.observe(899.875, SessionState.AUXILIARY_ACTIVE)
        self.assertEqual(before.consecutive_attempts, 1)
        boundary = self.observe(0.125, SessionState.MONITORING)
        self.assertEqual(boundary.consecutive_attempts, 0)
        self.assertEqual(boundary.attempts_in_window, 0)
        self.assertEqual(self.observe(0, SessionState.RESTART_WAIT).remaining, 10)

    def test_interrupted_stability_preserves_delay_tier(self):
        self.recover(10)
        self.observe(0, SessionState.MONITORING)
        self.observe(899, SessionState.UNKNOWN)
        self.observe(1, SessionState.MONITORING)
        result = self.observe(899, SessionState.MONITORING)
        self.assertEqual(result.attempts_in_window, 0)
        self.assertEqual(result.consecutive_attempts, 1)
        self.assertEqual(self.observe(0, SessionState.RESTART_WAIT).remaining, 30)

    def test_uncertain_and_healthy_states_cancel_absence(self):
        for state in (
            SessionState.UNKNOWN, SessionState.DEGRADED, SessionState.BLOCKED,
            SessionState.OPERATOR_REQUIRED, SessionState.MONITORING,
            SessionState.AUXILIARY_ACTIVE,
        ):
            with self.subTest(state=state):
                self.observe(0, SessionState.RESTART_WAIT)
                result = self.observe(20, state, claim=True)
                self.assertEqual(result.attempts_in_window, 0)
                again = self.observe(1, SessionState.RECOVERY_REQUIRED, claim=True)
                self.assertEqual(again.remaining, 10)
                self.assertEqual(again.state, TimerState.WAITING)

    def test_stop_at_deadline_is_terminal(self):
        self.observe(0, SessionState.RESTART_WAIT)
        stopped = self.observe(10, SessionState.STOPPED, claim=True)
        self.assertEqual(stopped.state, TimerState.STOPPED)
        self.assertEqual(stopped.attempts_in_window, 0)
        self.assertEqual(
            self.observe(120, SessionState.RECOVERY_REQUIRED, claim=True), stopped,
        )

    def test_stop_overrides_limit(self):
        self.three_recoveries()
        self.observe(0, SessionState.RECOVERY_REQUIRED)
        stopped = self.observe(0, SessionState.STOPPED)
        self.assertEqual(stopped.state, TimerState.STOPPED)

    def test_bad_clock_prevents_future_claims(self):
        for bad in (float('nan'), float('inf'), -1.0):
            with self.subTest(bad=bad):
                clock = Mock(side_effect=[0, bad, 60])
                timer = RecoveryTimer(clock=clock)
                timer.authenticated()
                timer.tick(SessionState.RESTART_WAIT)
                with self.assertRaisesRegex(RuntimeError, 'RECOVERY_CLOCK_INVALID'):
                    timer.tick(SessionState.RECOVERY_REQUIRED, claim=True)
                result = timer.tick(SessionState.RECOVERY_REQUIRED, claim=True)
                self.assertEqual(result.state, TimerState.STOPPED)
                self.assertEqual(result.attempts_in_window, 0)

    def test_h03_grace_counts_once_with_real_passive_session(self):
        path = r'c:\test\lge.exe'
        backend = Mock(paths={path})
        monitor = LgeMonitor(path, backend=backend, api=Mock(), clock=lambda: self.now)
        ctl = Mock(monitor=monitor)
        ctl.cancel.is_set.return_value = False
        ctl.guard.parent.target = SimpleNamespace(pid=101, created=100)
        ctl.guard.child.target = SimpleNamespace(pid=102, created=101)
        ctl.process.pid = 101
        ctl.process.poll.return_value = 0
        fence = Mock()
        fence.pending.return_value = False
        session = PassiveSession(ctl, fence)
        pair = ((101, 100), (102, 101))
        with patch.object(monitor, '_sample', side_effect=[pair, (), (), ()]):
            self.timer.tick(session.tick().state)
            self.now = 2
            self.assertEqual(self.timer.tick(session.tick().state).remaining, 10)
            self.now = 11.875
            early = self.timer.tick(session.tick().state, claim=True)
            self.assertEqual(early.state, TimerState.WAITING)
            self.now = 12
            due = self.timer.tick(session.tick().state, claim=True)
            self.assertEqual(due.state, TimerState.CLAIMED)
