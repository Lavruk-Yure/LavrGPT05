"""H06-05-04 FIX02 TEST_ONLY. Replay changing inventory during H04 startup.

Use synthetic snapshots and the H04 fake launcher. Verify one dispatch, time
limits, STOP and identity checks before login. No broker traffic or real UI.
"""

from dataclasses import replace
from unittest.mock import patch

from guardian.lge_launch_test_only import LaunchState
from guardian.lge_monitor_test_only import Observation, State
from guardian.tests.test_g07_05b05h04 import LaunchFixture


class InventoryTests(LaunchFixture):
    """Exercise the existing H04 launch fixture with an unstable snapshot."""

    def race(self):
        self.start()
        self.rows = [self.parent]
        self.check(LaunchState.WAIT_GROUP)
        self.rows.append(self.child)
        with patch.object(
            self.monitor, 'inventory_pids', side_effect=[{101}, {101, 102}],
        ):
            self.check(LaunchState.WAIT_GROUP)
        self.assertEqual(self.control.reason, 'UNSTABLE_INVENTORY')
        self.probe.assert_not_called()
        self.launcher.assert_called_once()

    def test_child_appears_between_samples(self):
        self.race()
        self.check(LaunchState.WAIT_LOGIN)
        self.check(LaunchState.LOGIN_REQUIRED)
        self.launcher.assert_called_once()

    def test_timeout_preserved_through_instability(self):
        self.race()
        with patch.object(self.monitor, 'poll', return_value=Observation(
            State.UNKNOWN, reason='UNSTABLE_INVENTORY',
        )):
            self.now = 29.99
            self.check(LaunchState.WAIT_GROUP)
            self.now = 30
            self.check(LaunchState.GROUP_TIMEOUT)
        self.probe.assert_not_called()
        self.launcher.assert_called_once()

    def test_stop_after_unstable_sample(self):
        self.race()
        self.control.stop()
        self.check(LaunchState.STOPPED)
        self.probe.assert_not_called()

    def test_parent_exit_after_race(self):
        self.race()
        self.process.poll.return_value = 1
        self.check(LaunchState.BLOCKED)
        self.probe.assert_not_called()

    def test_broker_loss_after_race(self):
        self.race()
        self.permit.return_value = False
        self.check(LaunchState.BLOCKED)
        self.probe.assert_not_called()

    def test_foreign_session_remains_blocked(self):
        self.start()
        self.rows = [replace(self.parent, session_id=2)]
        self.check(LaunchState.BLOCKED)
        self.probe.assert_not_called()

    def test_read_error_remains_blocked(self):
        self.start()
        with patch.object(self.monitor, 'inventory_pids', side_effect=OSError()):
            self.check(LaunchState.BLOCKED)
        self.probe.assert_not_called()

    def test_no_retry_after_group_binding(self):
        self.start()
        self.check(LaunchState.WAIT_LOGIN)
        with patch.object(self.monitor, 'poll', return_value=Observation(
            State.UNKNOWN, reason='UNSTABLE_INVENTORY',
        )):
            self.check(LaunchState.BLOCKED)
        self.probe.assert_called_once()

    def test_no_launch_on_uncertain_preflight(self):
        with patch.object(self.monitor, 'poll', return_value=Observation(
            State.UNKNOWN, reason='UNSTABLE_INVENTORY',
        )):
            self.check(LaunchState.BLOCKED)
        self.launcher.assert_not_called()
