"""G07-05B-05H-06-04 TEST_ONLY. Exercise one recovery through the CLI.

Synthetic process inventory, clock, UI and console drive real H04 launch
checks, H05 login, isolated SQLite fence and RAM store. Assert dispatch
counts, sticky blocks, zeroization and STOP. Never start an app or use TCP.
"""
import io
import os
import secrets
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian import lge_login_test_only as login
from guardian import lge_native_auth as native
from guardian.lge_monitor_test_only import LgeMonitor
from guardian.process_identity import NativeIdentity
from guardian.windows_backend import WindowsBackend

launch = login.launch


class RecoveryFixture(unittest.TestCase):
    """Share the simulated CLI, process inventory and pinned Paper listener."""

    recovery_flag = '--recover-once-test-only'

    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.root / 'LGE.exe'
        self.path.touch()
        self.config = self.root / 'LGE.conf'
        self.config.touch()
        self.broker = NativeIdentity(91, r'c:\lab\ibgateway.exe', 1, 20, b'u')
        self.owners = {91}
        self.rows = []
        self.processes = []
        self.inputs = []
        self.submits = []
        self.fail_submit = False
        self.controllers = []
        self.steps = []
        self.now = 0
        self.marker = secrets.token_hex(16)
        self.buffer = None
        self.fence = None
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(patch.dict(os.environ, LOCALAPPDATA=str(self.root)))
        login.AuthFence(self.root).provision()
        self.mock(login, 'fence_directory', return_value=self.root)
        self.prompt = self.mock(login, 'read_password', side_effect=self.password)
        self.mock(login, 'wait_new_window', return_value=88)
        self.mock(login, 'LgeUIA', side_effect=self.ui)
        self.mock(native, 'LgeUIA', side_effect=self.ui)
        self.mock(login, 'authorize_once', side_effect=self.authorize)
        self.mock(launch, 'WindowsBackend', side_effect=self.backend)
        self.mock(launch, 'LgeMonitor', side_effect=self.monitor)
        self.spawn = Mock(side_effect=self.start)
        self.enterContext(patch.object(
            launch, 'subprocess',
            SimpleNamespace(Popen=self.spawn, CREATE_NEW_PROCESS_GROUP=512),
        ))
        clock = self.mock(launch, 'time')
        clock.monotonic.return_value = 0
        factory = launch.make_controller

        def make(*args, **kwargs):
            ctl = factory(*args, **kwargs)
            ctl.cancel.wait = self.advance
            self.controllers.append(ctl)
            return ctl

        self.factory = self.mock(launch, 'make_controller', side_effect=make)

    def mock(self, module, name, **kwargs):
        return self.enterContext(patch.object(module, name, **kwargs))

    def password(self, store):
        store.put(bytearray(self.marker, 'utf-8'))
        with store.borrow() as view:
            self.buffer = view.obj

    def enter_password(self, form, store, fence):
        self.assertTrue(fence.pending())
        self.fence = fence
        with store.borrow() as view:
            self.assertIs(view.obj, self.buffer)
            self.assertEqual(view, self.marker.encode())
        self.inputs.append(form.hwnd)

    def submit(self, form, fence):
        self.assertTrue(fence.pending())
        self.submits.append(form.hwnd)
        if self.fail_submit:
            raise RuntimeError(self.marker)

    def ui(self, guard):
        ui = Mock(guard=guard)
        ui.signature.side_effect = lambda: SimpleNamespace(hwnd=self.rows[1].pid)
        ui.set_password.side_effect = self.enter_password
        ui.submit.side_effect = self.submit
        ui.authenticated_window.return_value = (88, (91, 88))
        return ui

    @staticmethod
    def authorize(*args, **kwargs):
        native.authorize_once(*args, **kwargs, pause=lambda _: None)

    def backend(self, paths, **kwargs):
        return WindowsBackend(paths, api=self, session_provider=lambda: 1, **kwargs)

    def monitor(self, path, **kwargs):
        return LgeMonitor(path, api=self, clock=lambda: self.now, **kwargs)

    def inventory(self, names):
        self.assertIn('lge.exe', names)
        return [self.broker, *self.rows]

    def read(self, pid):
        if pid == os.getpid():
            return replace(self.broker, pid=pid, executable=r'c:\python.exe')
        for row in [self.broker, *self.rows]:
            if row.pid == pid:
                return row
        raise PermissionError()

    def listener_pids(self, port):
        self.assertEqual(port, 4002)
        return self.owners

    def parent_pids(self):
        return {self.rows[0].pid: os.getpid(), self.rows[1].pid: self.rows[0].pid}

    def pair(self, pid):
        row = replace(self.broker, executable=str(self.path), pid=pid, created=pid)
        self.rows[:] = [row, replace(row, pid=pid + 1, created=pid + 1)]

    def start(self, command, *, cwd, shell, creationflags):
        self.assertEqual(command, [str(self.path).lower()])
        self.assertEqual(cwd, str(self.root).lower())
        self.assertFalse(shell)
        self.assertEqual(creationflags, 512)
        pid = 101 + len(self.processes) * 100
        self.pair(pid)
        process = Mock(pid=pid, args=command)
        process.poll.return_value = None
        self.processes.append(process)
        return process

    def advance(self, seconds):
        self.assertEqual(seconds, 1.0)
        self.now += 10
        if not self.steps:
            raise KeyboardInterrupt
        self.steps.pop(0)()

    def lose(self, code=0):
        self.rows.clear()
        self.processes[-1].poll.return_value = code

    @staticmethod
    def idle():
        pass

    def exercise(self, *steps, expected=130, omit='', extra=()):
        self.steps = list(steps)
        args = [
            '--lge-path', str(self.path), '--broker-path', self.broker.executable,
            '--port', '4002', '--confirm-paper-ready', '--launch-test-only',
            '--authorize-once', '--monitor-test-only', '--retain-password-for-run',
            self.recovery_flag, *extra,
        ]
        if omit:
            args.remove(omit)
        result = login.main(args)
        log = self.output.getvalue()
        self.assertNotIn(self.marker, log)
        self.assertEqual(result, expected, log)
        if self.buffer is not None:
            self.prompt.assert_called_once()
            self.assertFalse(any(self.buffer))
        for process in self.processes:
            process.kill.assert_not_called()
            process.terminate.assert_not_called()
        return log


class RecoveryTests(RecoveryFixture):
    """Use two distinct parent/GUI pairs and a pinned Paper listener."""

    def test_normal_exit_then_second_loss_no_third_launch(self):
        log = self.exercise(self.lose, self.idle, self.lose, self.idle, self.idle)
        self.assertEqual(self.spawn.call_count, 2)
        first, second = self.controllers
        self.assertIs(first.cancel, second.cancel)
        self.assertIs(first.permit, second.permit)
        self.assertIsNot(first.guard, second.guard)
        self.assertEqual(self.inputs, [102, 202])
        self.assertEqual(self.submits, [102, 202])
        self.assertEqual(log.count('RECOVERY_SUCCEEDED'), 1)
        self.assertEqual(log.count('TEST_ONLY MONITORING'), 2)
        self.assertIn('RECOVERY_LIMIT_REACHED', log)
        with login.AuthFence(self.root) as fence:
            self.assertFalse(fence.pending())

    def test_crash_with_tws_then_stop(self):
        self.broker = replace(self.broker, executable=r'c:\lab\tws.exe')
        log = self.exercise(lambda: self.lose(1), self.idle)
        self.assertEqual(self.submits, [102, 202])
        self.assertIn('RECOVERY_SUCCEEDED', log)
        self.assertIn('STOPPED NO_KILL', log)

    def test_legacy_run_remains_passive(self):
        log = self.exercise(self.lose, self.idle, omit='--recover-once-test-only')
        self.assertIn('RECOVERY_REQUIRED', log)
        self.spawn.assert_called_once()

    def test_requires_retention(self):
        self.exercise(omit='--retain-password-for-run', expected=2)
        self.prompt.assert_not_called()
        self.spawn.assert_not_called()

    def test_requires_monitor(self):
        self.exercise(omit='--monitor-test-only', expected=2)
        self.prompt.assert_not_called()
        self.spawn.assert_not_called()

    def test_stop_in_grace_period(self):
        log = self.exercise(self.lose)
        self.assertIn('RESTART_WAIT', log)
        self.spawn.assert_called_once()

    def test_parent_not_confirmed_exited(self):
        log = self.exercise(self.rows.clear, self.idle, self.idle)
        self.assertIn('PARENT_EXIT_UNVERIFIED', log)
        self.spawn.assert_called_once()

    def test_foreign_pair_after_exit_latches_until_stop(self):
        log = self.exercise(self.lose, lambda: self.pair(301), self.lose, self.idle)
        self.assertIn('UNOWNED_GROUP', log)
        self.assertIn('PASSWORD_CLEARED SESSION_BLOCKED', log)
        self.spawn.assert_called_once()

    def test_port_lost(self):
        log = self.exercise(self.lose, self.owners.clear, expected=2)
        self.assertIn('RECOVERY_BLOCKED', log)
        self.spawn.assert_called_once()

    def test_broker_pid_reused(self):
        def swap():
            self.broker = replace(self.broker, created=90)

        self.exercise(self.lose, swap, expected=2)
        self.spawn.assert_called_once()

    def test_config_missing(self):
        self.exercise(self.lose, self.config.unlink, expected=2)
        self.spawn.assert_called_once()

    def test_stop_before_recovery_dispatch(self):
        def stop():
            self.controllers[0].stop()

        self.exercise(self.lose, stop, expected=0)
        self.spawn.assert_called_once()

    def test_pending_during_grace(self):
        log = self.exercise(self.lose, lambda: self.fence.arm(), self.idle)
        self.assertIn('OPERATOR_REQUIRED', log)
        self.spawn.assert_called_once()

    def test_racing_group_during_new_controller_setup(self):
        def race():
            make = self.factory.side_effect

            def make_with_foreign(*args, **kwargs):
                ctl = make(*args, **kwargs)
                self.pair(301)
                return ctl

            self.factory.side_effect = make_with_foreign

        self.exercise(self.lose, race, expected=2)
        self.spawn.assert_called_once()
        self.assertEqual(self.inputs, [102])

    def test_failed_recovery_launch_no_retry(self):
        def fail():
            self.spawn.side_effect = OSError(self.marker)

        self.exercise(self.lose, fail, expected=2)
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(self.inputs, [102])

    def test_unknown_submit_keeps_pending(self):
        def fail():
            self.fail_submit = True

        log = self.exercise(self.lose, fail, expected=2)
        self.assertEqual(self.inputs, [102, 202])
        self.assertEqual(self.submits, [102, 202])
        self.assertIn('PENDING OPERATOR_REQUIRED', log)
        self.assertEqual(self.spawn.call_count, 2)
        with login.AuthFence(self.root) as fence:
            self.assertTrue(fence.pending())

    def test_fence_armed_between_preflight_and_dispatch(self):
        def arm_late():
            make = self.factory.side_effect

            def late(*args, **kwargs):
                ctl = make(*args, **kwargs)
                self.fence.arm()
                return ctl

            self.factory.side_effect = late

        log = self.exercise(self.lose, arm_late, expected=2)
        self.spawn.assert_called_once()
        self.assertIn('LAUNCH_DENIED', log)
        self.assertIn('PENDING OPERATOR_REQUIRED', log)

    def test_stop_during_second_launch(self):
        def stop_during_launch():
            def start_and_stop(*args, **kwargs):
                process = self.start(*args, **kwargs)
                self.controllers[0].stop()
                return process

            self.spawn.side_effect = start_and_stop

        log = self.exercise(self.lose, stop_during_launch, expected=2)
        self.assertEqual(self.spawn.call_count, 2)
        self.assertEqual(self.inputs, [102])
        self.assertIn('STOPPED', log)
