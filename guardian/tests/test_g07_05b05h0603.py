"""G07-05B-05H-06-03 TEST_ONLY. Verify RAM_ONLY lifetime across the H05/06 loop.

Use a fresh synthetic secret and temporary SQLite AuthFence per test. Fake the
console, native launch and UI. Inspect the actual mutable backing buffer during
RUN and after teardown. Exercise the CLI including STOP and failure paths.
"""
import io
import secrets
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian import lge_login_test_only as login
from guardian.lge_monitor_test_only import Observation, State

PAIR = ((101, 100), (102, 101))
READY = Observation(State.PROCESS_READY, PAIR)
LOST = Observation(State.LOST)
ARGS = [
    '--lge-path', r'C:\Lab\LGE.exe', '--broker-path', r'C:\Lab\tws.exe',
    '--port', '4002', '--confirm-paper-ready', '--launch-test-only',
    '--authorize-once', '--monitor-test-only', '--retain-password-for-run',
]


class RunPasswordTests(unittest.TestCase):
    def setUp(self):
        self.directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        login.AuthFence(self.directory).provision()
        self.output = io.StringIO()
        self.enterContext(redirect_stdout(self.output))
        self.enterContext(redirect_stderr(self.output))
        self.enterContext(
            patch.object(login, 'fence_directory', return_value=self.directory),
        )
        self.marker = secrets.token_hex(20)
        self.store = None
        self.buffer = None
        self.ui = Mock()
        guard = self.ui.guard
        guard.parent.target = SimpleNamespace(pid=101, created=100)
        guard.child.target = SimpleNamespace(pid=102, created=101)
        guard.window.return_value = 20
        form = SimpleNamespace(hwnd=10)
        self.ui.signature.return_value = form
        self.ui.authenticated_window.return_value = (20, (42, 20))
        self.ui.set_password.side_effect = self.input_password
        self.ctl = SimpleNamespace(
            guard=guard, process=Mock(pid=101), monitor=Mock(), cancel=Event(),
            probe=SimpleNamespace(ui=self.ui), signature=form,
            permit=Mock(return_value=True),
            state=login.launch.LaunchState.LOGIN_REQUIRED,
        )
        self.ctl.process.poll.return_value = None
        self.ctl.monitor.poll.return_value = READY
        self.enterContext(patch.object(login, 'LgeUIA', return_value=self.ui))
        self.enterContext(patch.object(login, 'wait_new_window', return_value=20))
        self.prompt = self.enterContext(
            patch.object(login, 'read_password', side_effect=self.read_password),
        )
        self.launcher = self.enterContext(
            patch.object(login.launch, 'run', side_effect=self.start),
        )
        self.steps = []
        self.enterContext(patch.object(self.ctl.cancel, 'wait', side_effect=self.wait))

    def read_password(self, store):
        self.store = store
        source = bytearray(self.marker, 'utf-8')
        store.put(source)
        self.assertFalse(any(source))
        with store.borrow() as view:
            self.buffer = view.obj

    def input_password(self, _form, store, _fence):
        self.assertIs(self.store, store)
        self.assert_retained()

    def start(self, _args, *, before_launch, on_login):
        before_launch()
        return on_login(self.ctl)

    def wait(self, _seconds):
        if self.steps:
            self.steps.pop(0)()
        else:
            self.ctl.cancel.set()

    def assert_retained(self):
        self.assertTrue(self.store.has_password())
        with self.store.borrow() as view:
            self.assertTrue(view.readonly)
            self.assertIs(view.obj, self.buffer)
            self.assertEqual(view, self.marker.encode())

    def assert_wiped(self):
        self.assertFalse(self.store.has_password())
        self.assertFalse(any(self.buffer))

    def verify_exit(self):
        self.assert_wiped()
        with self.assertRaises(RuntimeError):
            with self.store.borrow():
                self.fail('Closed store still readable')
        self.assertNotIn(self.marker, self.output.getvalue())
        self.assertNotIn(self.marker, repr(self.store))
        for path in self.directory.iterdir():
            if path.is_file():
                self.assertNotIn(self.marker.encode(), path.read_bytes())
        self.prompt.assert_called_once()
        self.launcher.assert_called_once()

    def test_keeps_same_buffer_until_stop_after_loss(self):
        def lose():
            self.assert_retained()
            self.ctl.process.poll.return_value = 0
            self.ctl.monitor.poll.return_value = LOST

        self.steps = [lose, self.assert_retained, self.assert_retained]
        self.assertEqual(login.main(ARGS), 0)
        self.assertIn('RECOVERY_REQUIRED', self.output.getvalue())
        self.assertIn('PASSWORD_STORE_CLOSED RUN_END', self.output.getvalue())
        self.ui.submit.assert_called_once()
        self.ui.set_password.assert_called_once()
        self.verify_exit()

    def test_auxiliary_and_partial_group_keep_secret(self):
        self.ctl.monitor.poll.side_effect = [
            Observation(State.AUXILIARY_ACTIVE, PAIR),
            Observation(State.DEGRADED, PAIR[:1]), Observation(State.RESTART_WAIT),
            READY,
        ]
        self.steps = [self.assert_retained] * 3
        self.assertEqual(login.main(ARGS), 0)
        self.verify_exit()

    def test_temporary_conflict_retains_secret(self):
        self.ctl.monitor.poll.side_effect = [
            Observation(State.CONFLICT), Observation(State.UNKNOWN), READY,
        ]
        self.steps = [self.assert_retained, self.assert_retained]
        self.assertEqual(login.main(ARGS), 0)
        self.verify_exit()

    def test_new_group_revokes_before_next_poll(self):
        other = ((101, 200), (102, 201))
        self.ctl.monitor.poll.return_value = Observation(State.PROCESS_READY, other)
        self.steps = [self.assert_wiped, self.assert_wiped]
        self.assertEqual(login.main(ARGS), 0)
        self.assertEqual(self.output.getvalue().count('PASSWORD_CLEARED'), 1)
        self.assertIn('UNOWNED_GROUP', self.output.getvalue())
        self.verify_exit()

    def test_pending_during_monitor_revokes_without_resolution(self):
        def change_fence():
            active_fence = self.ui.submit.call_args.args[1]
            active_fence.arm()
            return READY

        def verify_revoked():
            self.assert_wiped()
            self.ctl.cancel.set()

        self.ctl.monitor.poll.side_effect = change_fence
        self.steps = [verify_revoked]
        self.assertEqual(login.main(ARGS), 0)
        self.assertIn('OPERATOR_REQUIRED', self.output.getvalue())
        with login.AuthFence(self.directory) as active:
            self.assertTrue(active.pending())
        self.verify_exit()

    def test_interrupted_monitor(self):
        self.ctl.cancel.wait.side_effect = KeyboardInterrupt()
        self.assertEqual(login.main(ARGS), 130)
        self.assertIn('STOPPED NO_KILL', self.output.getvalue())
        self.verify_exit()

    def test_abort_after_prompt(self):
        def abort(_args, *, before_launch, on_login):
            self.assertTrue(callable(on_login))
            before_launch()
            return 2

        self.launcher.side_effect = abort
        self.assertEqual(login.main(ARGS), 2)
        self.ui.submit.assert_not_called()
        self.verify_exit()

    def test_failed_monitor_wipes_without_logging_error_text(self):
        self.ctl.monitor.poll.side_effect = OSError(self.marker)
        self.assertEqual(login.main(ARGS), 2)
        self.verify_exit()

    def test_interrupted_submit_leaves_fence_pending(self):
        self.ui.submit.side_effect = KeyboardInterrupt()
        self.assertEqual(login.main(ARGS), 130)
        self.ui.submit.assert_called_once()
        with login.AuthFence(self.directory) as fence:
            self.assertTrue(fence.pending())
        self.verify_exit()

    def test_inherited_pending_rejects_before_password(self):
        with login.AuthFence(self.directory) as fence:
            fence.arm()
        self.assertEqual(login.main(ARGS), 2)
        self.prompt.assert_not_called()
        self.launcher.assert_not_called()

    def test_legacy_monitor_still_wipes_before_first_wait(self):
        self.steps = [self.assert_wiped]
        self.assertEqual(login.main(ARGS[:-1]), 0)
        self.assertIn('PASSWORD_CLEARED MONITOR_ONLY', self.output.getvalue())
        self.verify_exit()

    def test_one_shot_still_returns_immediately(self):
        self.assertEqual(login.main(ARGS[:-2]), 0)
        self.ctl.monitor.poll.assert_not_called()
        self.verify_exit()

    def test_requires_monitor_flag(self):
        self.assertEqual(login.main(ARGS[:-2] + ARGS[-1:]), 2)
        self.prompt.assert_not_called()
        self.launcher.assert_not_called()
