"""G07-05B-05H-06-02 TEST_ONLY. Regression with simulated process inventory.

Cover loss, uncertainty, unexpected replacement, auxiliary probes and STOP.
An integration test exercises the H05 callback and one Submit with fake UI.
"""
import os
import sqlite3
import unittest
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

from guardian import lge_login_test_only as login
from guardian.guardian_credentials import LgePasswordStore
from guardian.lge_monitor_test_only import LgeMonitor, Observation, State
from guardian.lge_passive_session_test_only import PassiveSession, SessionState
from guardian.process_identity import NativeIdentity
from guardian.windows_backend import WindowsBackend


PATH = r'C:\Lab\LGE.exe'


class PassiveTests(unittest.TestCase):
    def setUp(self):
        self.now = 0.0
        self.parent = NativeIdentity(101, PATH, 1, 100, b'user')
        self.child = replace(self.parent, pid=102, created=101)
        self.rows = [self.parent, self.child]
        self.links = {101: 50, 102: 101}
        self.command = PATH + ' -m core.ctrader_account_snapshot_probe_runner'
        self.launcher = Mock()
        self.backend = WindowsBackend(
            [PATH], api=self, session_provider=lambda: 1, launcher=self.launcher,
        )
        self.monitor = LgeMonitor(
            PATH, backend=self.backend, api=self, clock=lambda: self.now,
            command_reader=lambda _pid: self.command,
        )
        first = self.monitor.poll()
        self.assertEqual(first.state, State.PROCESS_READY)
        self.proc = Mock(pid=101)
        self.proc.poll.return_value = None
        self.fence = Mock()
        self.fence.pending.return_value = False
        self.cancel = Event()
        self.controller = SimpleNamespace(
            guard=SimpleNamespace(
                parent=SimpleNamespace(target=self.parent),
                child=SimpleNamespace(target=self.child),
            ),
            process=self.proc, monitor=self.monitor, cancel=self.cancel,
        )
        self.watch = PassiveSession(self.controller, self.fence)
        self.addCleanup(self.launcher.assert_not_called)

    def inventory(self, names):
        self.assertIn('lge.exe', names)
        return self.rows

    def parent_pids(self):
        return self.links

    def read(self, pid):
        if pid == os.getpid():
            return replace(self.parent, pid=pid, executable=r'C:\python.exe')
        for row in self.rows:
            if row.pid == pid:
                return row
        raise PermissionError()

    def check(self, state):
        status = self.watch.tick()
        self.assertEqual(status.state, state)
        self.fence.arm.assert_not_called()
        self.fence.resolve_ready.assert_not_called()
        return status

    def disappear(self):
        self.rows = []
        self.proc.poll.return_value = 0

    def confirm_absence(self):
        self.disappear()
        self.check(SessionState.RESTART_WAIT)
        self.now += 10.0
        return self.check(SessionState.RECOVERY_REQUIRED)

    def new_group(self):
        self.rows = [replace(self.parent, pid=103, created=200),
                     replace(self.child, pid=104, created=201)]
        self.links = {103: 50, 104: 103}

    def test_steady_group(self):
        for _ in range(3):
            self.check(SessionState.MONITORING)

    def test_auxiliary_returns_to_monitoring(self):
        self.rows.append(replace(self.child, pid=103, created=110))
        self.links[103] = 102
        self.check(SessionState.AUXILIARY_ACTIVE)
        self.rows.pop()
        self.check(SessionState.MONITORING)

    def test_partial_then_confirmed_loss(self):
        self.rows.pop()
        self.check(SessionState.DEGRADED)
        self.disappear()
        self.check(SessionState.RESTART_WAIT)
        self.now = 9.99
        self.check(SessionState.RESTART_WAIT)
        self.now = 10.0
        self.check(SessionState.RECOVERY_REQUIRED)
        self.check(SessionState.RECOVERY_REQUIRED)

    def test_loss_requires_parent_exit(self):
        self.rows = []
        self.check(SessionState.RESTART_WAIT)
        self.now = 10.0
        self.assertEqual(self.check(SessionState.UNKNOWN).reason,
                         'PARENT_EXIT_UNVERIFIED')
        self.proc.poll.return_value = 1
        self.check(SessionState.RECOVERY_REQUIRED)

    def test_invalid_snapshot_resets_absence(self):
        self.disappear()
        self.check(SessionState.RESTART_WAIT)
        self.now = 9
        with patch.object(self.backend, 'snapshot', side_effect=OSError()):
            self.check(SessionState.UNKNOWN)
        self.now = 12
        self.check(SessionState.RESTART_WAIT)
        self.now = 22
        self.check(SessionState.RECOVERY_REQUIRED)

    def test_transient_conflict(self):
        self.rows.append(replace(self.child, pid=103))
        self.check(SessionState.BLOCKED)
        self.rows.pop()
        self.check(SessionState.MONITORING)

    def test_replaced_pair_stays_blocked_after_disappearance(self):
        self.new_group()
        self.assertEqual(self.check(SessionState.BLOCKED).reason, 'UNOWNED_GROUP')
        self.check(SessionState.BLOCKED)
        self.disappear()
        self.check(SessionState.BLOCKED)
        self.now = 10.0
        status = self.check(SessionState.BLOCKED)
        self.assertEqual(status.observation.state, State.LOST)

    def test_reused_pid(self):
        self.rows[1] = replace(self.child, created=200)
        self.check(SessionState.BLOCKED)

    def test_unowned_single_process(self):
        self.rows = [replace(self.child, pid=103)]
        self.assertEqual(self.check(SessionState.BLOCKED).reason, 'UNOWNED_GROUP')

    def test_new_group_after_loss(self):
        self.confirm_absence()
        self.new_group()
        self.check(SessionState.BLOCKED)

    def test_reappearance_after_loss(self):
        self.confirm_absence()
        self.rows = [self.parent, self.child]
        status = self.check(SessionState.BLOCKED)
        self.assertEqual(status.reason, 'GROUP_REAPPEARED_AFTER_LOSS')

    def test_fence_pending_remains_blocked(self):
        self.fence.pending.return_value = True
        self.assertEqual(self.check(SessionState.OPERATOR_REQUIRED).reason,
                         'FENCE_PENDING')
        self.fence.pending.return_value = False
        self.disappear()
        self.check(SessionState.OPERATOR_REQUIRED)
        self.now = 10.0
        self.check(SessionState.OPERATOR_REQUIRED)

    def test_fence_read_failure(self):
        self.fence.pending.side_effect = sqlite3.Error('private value')
        result = self.check(SessionState.OPERATOR_REQUIRED)
        self.assertEqual(result.reason, 'FENCE_UNAVAILABLE')
        self.assertNotIn('private', result.diagnostic())

    def test_broker_changes_do_not_interrupt_process_monitoring(self):
        broker = replace(self.child, pid=400, executable=r'C:\Jts\tws.exe')
        self.rows.append(broker)
        self.check(SessionState.MONITORING)
        self.rows.pop()
        self.check(SessionState.MONITORING)

    def test_stop_before_poll(self):
        self.cancel.set()
        with patch.object(self.monitor, 'poll') as poll:
            self.check(SessionState.STOPPED)
            poll.assert_not_called()

    def test_stop_during_poll(self):
        def stop():
            self.cancel.set()
            return Observation(State.LOST)

        with patch.object(self.monitor, 'poll', side_effect=stop):
            self.check(SessionState.STOPPED)

    def test_run_continues_after_loss_until_stop(self):
        self.confirm_absence()

        def stop(_seconds):
            self.cancel.set()

        with (patch.object(self.cancel, 'wait', side_effect=stop) as wait,
              patch('builtins.print') as output):
            self.assertEqual(self.watch.run(), 0)
        wait.assert_called_once_with(1.0)
        messages = [call.args[0] for call in output.call_args_list]
        self.assertIn('RECOVERY_REQUIRED', messages[0])
        self.assertIn('STOPPED', messages[-1])


class IntegrationTests(unittest.TestCase):
    def test_opt_in_keeps_single_submit_and_clears_password_before_monitoring(self):
        form = SimpleNamespace(hwnd=10)
        ui = Mock()
        ui.signature.return_value = form
        ui.authenticated_window.return_value = (20, (5, 6))
        guard = ui.guard
        guard.parent.target = SimpleNamespace(pid=101, created=100)
        guard.child.target = SimpleNamespace(pid=102, created=101)
        guard.window.return_value = 20
        process = Mock(pid=101)
        process.poll.return_value = None
        ctl = SimpleNamespace(
            guard=guard, process=process, probe=SimpleNamespace(ui=ui),
            monitor=Mock(), cancel=Event(), signature=form,
            permit=Mock(return_value=True),
            state=login.launch.LaunchState.LOGIN_REQUIRED,
        )
        fence = MagicMock()
        fence.__enter__.return_value = fence
        fence.pending.return_value = False

        def pending(value):
            fence.pending.return_value = value

        fence.arm.side_effect = lambda: pending(True)
        fence.resolve_ready.side_effect = lambda: pending(False)
        store_ref: list[LgePasswordStore] = []
        dispatch = Mock()

        def prompt(store):
            store_ref.append(store)
            store.put(bytearray(b'fake-only'))

        def inventory():
            self.assertFalse(store_ref[0].has_password())
            return Observation(State.PROCESS_READY, ((101, 100), (102, 101)))

        def start(_args, *, before_launch, on_login):
            ctl.monitor.poll.return_value = Observation(State.ABSENT)
            self.assertTrue(login.launch.prepare_launch(ctl, before_launch))
            dispatch()
            ctl.monitor.poll.side_effect = inventory
            return on_login(ctl)

        args = SimpleNamespace(confirm_paper_ready=True, launch_test_only=True,
                               authorize_once=True, monitor_test_only=True)

        def stop(_seconds):
            ctl.cancel.set()

        with (patch.object(login, 'AuthFence', return_value=fence),
              patch.object(login, 'read_password', side_effect=prompt),
              patch.object(login, 'LgeUIA', return_value=ui),
              patch.object(login.launch, 'run', side_effect=start),
              patch.object(ctl.cancel, 'wait', side_effect=stop)):
            self.assertEqual(login.run(args), 0)
        dispatch.assert_called_once()
        ui.set_password.assert_called_once()
        ui.submit.assert_called_once()
        fence.resolve_ready.assert_called_once()
