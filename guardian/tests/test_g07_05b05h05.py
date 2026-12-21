"""TEST_ONLY H05. Fake windows, processes and fence. Never start LGE."""
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian import lge_login_test_only as login
from guardian.guardian_credentials import LgePasswordStore


class TestLogin(unittest.TestCase):
    def setUp(self):
        self.form = SimpleNamespace(hwnd=10)
        self.ui = Mock()
        self.ui.signature.return_value = self.form
        self.ui.authenticated_window.return_value = (20, (5, 6))
        self.guard = self.ui.guard
        self.guard.window.return_value = 20
        self.fresh = self.enterContext(
            patch.object(login, 'LgeUIA', return_value=self.ui),
        )
        self.guard.parent.target.pid = 100
        self.ctl = Mock()
        self.ctl.process.pid = 100
        self.ctl.process.poll.return_value = None
        self.ctl.permit.return_value = True
        self.ctl.cancel.is_set.return_value = False
        self.ctl.state = login.launch.LaunchState.LOGIN_REQUIRED
        self.ctl.guard = self.guard
        self.ctl.signature = self.form
        self.ctl.probe.ui = self.ui
        self.session = login.LoginSession(self.ctl)
        self.store = LgePasswordStore()
        self.addCleanup(self.store.close)
        self.store.put(bytearray(b'example-only'))
        self.fence = Mock()
        self.fence.pending.return_value = False
        self.fence.arm.side_effect = lambda: self.pending(True)
        self.fence.resolve_ready.side_effect = lambda: self.pending(False)

    def pending(self, value):
        self.fence.pending.return_value = value

    def perform(self):
        self.session.login(self.store, self.fence, permitted=True)

    def denied(self):
        with self.assertRaises(RuntimeError):
            self.perform()
        self.ui.submit.assert_not_called()

    def test_two_observations_one_submit(self):
        self.perform()
        self.assertEqual(self.ui.authenticated_window.call_count, 2)
        with self.assertRaises(RuntimeError):
            self.perform()
        self.ui.set_password.assert_called_once()
        self.ui.submit.assert_called_once()
        self.fence.claim_submission.assert_called_once()
        self.assertFalse(self.fence.pending())

    def test_no_permission(self):
        with self.assertRaises(RuntimeError):
            self.session.login(self.store, self.fence)
        self.fence.arm.assert_not_called()

    def test_inherited_pending(self):
        self.pending(True)
        self.denied()
        self.ui.set_password.assert_not_called()

    def test_changed_signature(self):
        self.ui.signature.return_value = SimpleNamespace(hwnd=12)
        self.denied()
        self.fence.arm.assert_not_called()

    def test_stop_before(self):
        self.ctl.cancel.is_set.return_value = True
        self.denied()
        self.fence.arm.assert_not_called()

    def test_stop_during_input(self):
        def stop(*_args):
            self.ctl.cancel.is_set.return_value = True

        self.ui.set_password.side_effect = stop
        self.denied()
        self.ui.clear_password.assert_called_once()
        self.assertTrue(self.fence.pending())

    def test_stop_after_submit(self):
        def stop(*_args):
            self.ctl.cancel.is_set.return_value = True

        self.ui.submit.side_effect = stop
        with self.assertRaises(RuntimeError):
            self.perform()
        self.ui.submit.assert_called_once()
        self.ui.clear_password.assert_not_called()
        self.assertTrue(self.fence.pending())

    def test_broker_lost(self):
        self.ctl.permit.return_value = False
        self.denied()

    def test_foreign_parent(self):
        self.ctl.process.pid = 999
        self.denied()

    def test_process_exited(self):
        self.ctl.process.poll.return_value = 0
        self.denied()

    def test_guard_changed(self):
        self.ctl.guard = Mock()
        self.denied()

    def test_no_password(self):
        self.store.clear()
        self.denied()
        self.fence.arm.assert_not_called()

    def test_invoke_interrupted(self):
        self.ui.submit.side_effect = KeyboardInterrupt()
        with self.assertRaises(KeyboardInterrupt):
            self.perform()
        with self.assertRaises(RuntimeError):
            self.perform()
        self.ui.submit.assert_called_once()
        self.assertTrue(self.fence.pending())

    def test_no_flag_no_launch(self):
        with patch.object(login.launch, 'run') as start:
            result = login.main([
                '--lge-path', 'test', '--broker-path', 'broker', '--port', '7497',
                '--confirm-paper-ready', '--launch-test-only',
            ])
            self.assertEqual(result, 2)
            start.assert_not_called()

    def test_no_prompt_if_running(self):
        self.ctl.monitor.poll.return_value.state = login.launch.State.STARTING
        prompt = Mock()
        self.assertFalse(login.launch.prepare_launch(self.ctl, prompt))
        prompt.assert_not_called()

    def test_no_prompt_without_broker(self):
        self.ctl.permit.return_value = False
        prompt = Mock()
        self.assertFalse(login.launch.prepare_launch(self.ctl, prompt))
        prompt.assert_not_called()

    def test_cancel_before_launch(self):
        self.ctl.monitor.poll.return_value.state = login.launch.State.ABSENT
        prompt = Mock(side_effect=KeyboardInterrupt())
        with self.assertRaises(KeyboardInterrupt):
            login.launch.prepare_launch(self.ctl, prompt)
        self.ctl.tick.assert_not_called()

    def test_password_before_login(self):
        args = SimpleNamespace(confirm_paper_ready=True, launch_test_only=True,
                               authorize_once=True)
        self.ctl.monitor.poll.return_value.state = login.launch.State.ABSENT
        self.fence.__enter__ = Mock(return_value=self.fence)
        self.fence.__exit__ = Mock(return_value=False)
        events = []

        def prompt(store):
            events.append('prompt')
            store.put(bytearray(b'fake-only'))

        def start(_args, *, on_login, before_launch):
            self.assertTrue(login.launch.prepare_launch(self.ctl, before_launch))
            events.append('dispatch')
            result = on_login(self.ctl)
            events.append('complete')
            return result

        with (patch.object(login, 'AuthFence', return_value=self.fence),
              patch.object(login, 'read_password', side_effect=prompt),
              patch.object(login.launch, 'run', side_effect=start)):
            self.assertEqual(login.run(args), 0)
        self.assertEqual(events, ['prompt', 'dispatch', 'complete'])
        self.ui.submit.assert_called_once()

    def test_stale_root_reconnects_without_resubmit(self):
        self.ui.authenticated_window.side_effect = [
            RuntimeError('UIA_ROOT_NOT_READY'), (20, (5, 6)), (20, (5, 6)),
        ]
        self.perform()
        self.assertEqual(self.fresh.call_count, 2)
        self.ui.set_password.assert_called_once()
        self.ui.submit.assert_called_once()
        self.fence.resolve_ready.assert_called_once()

    def test_window_timeout_preserves_pending(self):
        with patch.object(
            login, 'wait_new_window', side_effect=RuntimeError('TIMEOUT'),
        ):
            with self.assertRaises(RuntimeError):
                self.perform()
        self.ui.submit.assert_called_once()
        self.assertTrue(self.fence.pending())
        self.fence.resolve_ready.assert_not_called()

    def test_foreign_window_is_not_transient(self):
        self.ui.authenticated_window.side_effect = RuntimeError('UIA_ROOT_INVALID')
        with self.assertRaisesRegex(RuntimeError, 'UIA_ROOT_INVALID'):
            self.perform()
        self.ui.submit.assert_called_once()
        self.assertTrue(self.fence.pending())

    def test_changed_runtime_id_requires_new_pair(self):
        self.ui.authenticated_window.side_effect = [
            (20, (1,)), (20, (2,)), (20, (2,)), (20, (2,)),
        ]
        self.perform()
        self.assertEqual(self.ui.authenticated_window.call_count, 4)
        self.ui.submit.assert_called_once()
