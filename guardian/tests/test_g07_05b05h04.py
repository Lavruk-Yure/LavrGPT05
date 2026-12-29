"""H04 TEST_ONLY. Synthetic inventory and Popen stand-in only."""
import os
import unittest
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian.lge_launch_test_only import ControlledLaunch, LaunchState, PaperPermit
from guardian.lge_monitor_test_only import LgeMonitor
from guardian.process_identity import NativeIdentity
from guardian.windows_backend import WindowsBackend

PATH = r'c:\test\lge.exe'
TWS = r'c:\test\tws.exe'


class LaunchFixture(unittest.TestCase):
    """Shared synthetic launch environment for H04 and inventory tests."""

    def setUp(self):
        self.now = 0
        self.parent = NativeIdentity(101, PATH, 1, 100, b'user')
        self.child = replace(self.parent, pid=102, created=105)
        self.rows = []
        self.process = SimpleNamespace(
            pid=101, args=[PATH], poll=Mock(return_value=None),
        )
        self.launcher = Mock(return_value=self.process)
        self.backend = WindowsBackend(
            [PATH, TWS], api=self, session_provider=lambda: 1,
            launch_paths=[PATH], launcher=self.launcher,
        )
        self.monitor = LgeMonitor(PATH, backend=self.backend, api=self)
        self.probe = Mock(return_value='stable')
        self.permit = Mock(return_value=True)
        self.control = ControlledLaunch(
            self.monitor, self.permit, self.probe, clock=lambda: self.now,
        )
        self.enterContext(patch('pathlib.Path.is_file', return_value=True))

    def inventory(self, names):
        self.assertIn('lge.exe', names)
        return self.rows

    def read(self, pid):
        if pid == os.getpid():
            return replace(self.parent, pid=pid, executable=r'C:\python.exe')
        for row in self.rows:
            if row.pid == pid:
                return row
        raise PermissionError()

    @staticmethod
    def parent_pids():
        return {101: os.getpid(), 102: 101}

    def check(self, expected):
        self.assertEqual(self.control.tick(), expected)

    def start(self):
        self.check(LaunchState.WAIT_GROUP)
        self.rows = [self.parent, self.child]


class LaunchTests(LaunchFixture):
    def test_one_launch(self):
        self.start()
        self.check(LaunchState.WAIT_LOGIN)
        self.check(LaunchState.LOGIN_REQUIRED)
        self.check(LaunchState.LOGIN_REQUIRED)
        self.launcher.assert_called_once()
        self.assertEqual(self.launcher.call_args.args[0], [PATH])

    def test_denied(self):
        self.permit.return_value = False
        self.check(LaunchState.BLOCKED)
        self.launcher.assert_not_called()

    def test_stop_before(self):
        self.control.stop()
        self.check(LaunchState.STOPPED)
        self.launcher.assert_not_called()

    def test_stop_group(self):
        self.start()
        self.control.stop()
        self.check(LaunchState.STOPPED)
        self.probe.assert_not_called()

    def test_stop_login(self):
        self.start()
        self.check(LaunchState.WAIT_LOGIN)
        self.control.stop()
        self.check(LaunchState.STOPPED)
        self.probe.assert_called_once()

    def test_partial_present(self):
        self.rows = [self.parent]
        self.check(LaunchState.BLOCKED)
        self.launcher.assert_not_called()

    def test_present(self):
        self.rows = [self.parent, self.child]
        self.check(LaunchState.BLOCKED)
        self.launcher.assert_not_called()

    def test_group_deadline(self):
        self.start()
        self.rows.pop()
        self.now = 29.99
        self.check(LaunchState.WAIT_GROUP)
        self.now = 30
        self.check(LaunchState.GROUP_TIMEOUT)
        self.check(LaunchState.GROUP_TIMEOUT)
        self.launcher.assert_called_once()

    def test_login_deadline(self):
        self.start()
        self.probe.return_value = None
        self.check(LaunchState.WAIT_LOGIN)
        self.now = 60
        self.check(LaunchState.LOGIN_TIMEOUT)

    def test_foreign_parent(self):
        self.process.pid = 103
        self.start()
        self.check(LaunchState.BLOCKED)

    def test_replaced_child(self):
        self.start()
        self.check(LaunchState.WAIT_LOGIN)
        self.rows[1] = replace(self.child, created=106)
        self.check(LaunchState.BLOCKED)

    def test_exit(self):
        self.start()
        self.process.poll.return_value = 0
        self.check(LaunchState.BLOCKED)
        self.launcher.assert_called_once()

    def test_permission_lost(self):
        self.start()
        self.permit.return_value = False
        self.check(LaunchState.BLOCKED)
        self.probe.assert_not_called()

    def test_changed_form(self):
        self.start()
        self.probe.side_effect = [1, 2, 2]
        self.check(LaunchState.WAIT_LOGIN)
        self.check(LaunchState.WAIT_LOGIN)
        self.check(LaunchState.LOGIN_REQUIRED)

    def test_broker_gate(self):
        gate = PaperPermit(self.monitor, TWS, 7497)
        self.assertFalse(gate())
        broker = replace(self.parent, pid=400, executable=TWS)
        self.rows = [broker]
        self.backend.listener_status = Mock(return_value='LISTENER_CONFLICT')
        self.assertFalse(gate())
        self.backend.listener_status.return_value = 'LISTENING_OWNED'
        self.assertTrue(gate())
        self.rows.append(replace(broker, pid=401))
        self.assertFalse(gate())

    def test_revoke_before_dispatch(self):
        self.permit.side_effect = [True, False]
        self.check(LaunchState.BLOCKED)
        self.launcher.assert_not_called()

    def test_probe_block_diagnostic(self):
        self.start()
        self.probe.side_effect = RuntimeError('UIA_ROOT_INVALID')
        self.check(LaunchState.BLOCKED)
        self.assertIn('STAGE=LOGIN_PROBE', self.control.diagnostic())
        self.assertIn('REASON=UIA_ROOT_INVALID', self.control.diagnostic())
        self.launcher.assert_called_once()

    def test_diagnostic_no_exception_text(self):
        self.start()
        self.probe.side_effect = RuntimeError('private value')
        self.check(LaunchState.BLOCKED)
        self.assertNotIn('private value', self.control.diagnostic())

    def test_diagnostic_parent_exit(self):
        self.start()
        self.process.poll.return_value = 7
        self.check(LaunchState.BLOCKED)
        self.assertIn('EXIT=7', self.control.diagnostic())
