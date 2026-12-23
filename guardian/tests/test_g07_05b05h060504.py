"""G07-05B-05H-06-05-04 TEST_ONLY. STOP at recovery boundaries.

Drive the real CLI and temporary AuthFence with simulated Windows inventory,
UI and monotonic ticks. Inject cooperative STOP or KeyboardInterrupt.
Assert the terminal marker, launch/input/submit counts, password cleanup,
fence persistence, and absence of process termination.
"""

from unittest.mock import Mock

from guardian import lge_login_test_only as login
from guardian import lge_native_auth as native
from guardian.lge_main_wait_test_only import wait_new_window
from guardian.tests.test_g07_05b05h0604 import RecoveryFixture


class RepeatedStopTests(RecoveryFixture):
    """Interrupt a RUN at a chosen boundary of its next recovery."""

    recovery_flag = '--recover-multiple-test-only'

    def stop(self):
        self.controllers[0].stop()

    @staticmethod
    def interrupt():
        raise KeyboardInterrupt

    def verify_stop(self, log, *, launches, inputs, submits, pending):
        self.assertIn('TEST_ONLY STOPPED NO_KILL NO_RETRY', log)
        self.assertIn('PASSWORD_STORE_CLOSED RUN_END', log)
        self.assertEqual(len(self.processes), launches)
        self.assertEqual(len(self.inputs), inputs)
        self.assertEqual(len(self.submits), submits)
        self.assertEqual(log.count('RECOVERY_SUCCEEDED'), 0)
        with login.AuthFence(self.root) as fence:
            self.assertEqual(fence.pending(), pending)
        if pending:
            self.assertIn('PENDING OPERATOR_REQUIRED NO_RETRY', log)

    def test_stop_during_first_grace(self):
        log = self.exercise(self.lose, self.stop, expected=0)
        self.verify_stop(log, launches=1, inputs=1, submits=1, pending=False)

    def test_ctrl_c_during_first_grace(self):
        log = self.exercise(self.lose, self.interrupt)
        self.verify_stop(log, launches=1, inputs=1, submits=1, pending=False)

    def test_stop_during_recovery_controller_preparation(self):
        def install():
            make = self.factory.side_effect

            def stopped(*args, **kwargs):
                ctl = make(*args, **kwargs)
                self.stop()
                return ctl

            self.factory.side_effect = stopped

        log = self.exercise(self.lose, install, expected=0)
        self.verify_stop(log, launches=1, inputs=1, submits=1, pending=False)

    def test_stop_during_native_launch(self):
        def install():
            def stopped(*args, **kwargs):
                proc = self.start(*args, **kwargs)
                self.stop()
                return proc

            self.spawn.side_effect = stopped

        log = self.exercise(self.lose, install, expected=0)
        self.verify_stop(log, launches=2, inputs=1, submits=1, pending=False)

    def stop_at_launch_state(self, wanted, action):
        def install():
            def pause(_seconds):
                if len(self.controllers) == 2 and self.controllers[-1].state == wanted:
                    action()

            login.launch.time.sleep.side_effect = pause

        return install

    def test_stop_wait_group(self):
        log = self.exercise(
            self.lose, self.stop_at_launch_state(login.launch.LaunchState.WAIT_GROUP,
                                                 self.stop), expected=0,
        )
        self.assertIn('WAIT_GROUP NO_SUBMIT', log)
        self.verify_stop(log, launches=2, inputs=1, submits=1, pending=False)

    def test_ctrl_c_wait_login(self):
        log = self.exercise(
            self.lose, self.stop_at_launch_state(login.launch.LaunchState.WAIT_LOGIN,
                                                 self.interrupt),
        )
        self.assertIn('WAIT_LOGIN NO_SUBMIT', log)
        self.verify_stop(log, launches=2, inputs=1, submits=1, pending=False)

    def test_stop_after_reading_form_before_password_input(self):
        def install():
            original = login.LoginSession.set_password

            def set_password(session, form, store, fence):
                read = session.ui.signature

                def read_and_stop():
                    result = read()
                    self.stop()
                    return result

                session.ui.signature = Mock(side_effect=read_and_stop)
                return original(session, form, store, fence)

            self.mock(login.LoginSession, 'set_password', autospec=True,
                      side_effect=set_password)

        log = self.exercise(self.lose, install, expected=0)
        self.verify_stop(log, launches=2, inputs=1, submits=1, pending=True)

    def test_stop_after_input_clears_original_form_without_submit(self):
        cleared = Mock()

        def install():
            original = self.ui

            def ui(guard):
                result = original(guard)

                def input_and_stop(form, store, fence):
                    self.enter_password(form, store, fence)
                    self.stop()

                result.set_password.side_effect = input_and_stop
                result.clear_password = cleared
                return result

            login.LgeUIA.side_effect = ui
            # Launch.LoginProbe imports this same class from the native module.
            native.LgeUIA.side_effect = ui

        log = self.exercise(self.lose, install, expected=0)
        self.verify_stop(log, launches=2, inputs=2, submits=1, pending=True)
        cleared.assert_called_once()

    def test_ctrl_c_during_submit_keeps_pending(self):
        def install():
            original = self.ui

            def ui(guard):
                result = original(guard)

                def submit(form, fence):
                    self.submit(form, fence)
                    self.interrupt()

                result.submit.side_effect = submit
                return result

            login.LgeUIA.side_effect = ui
            native.LgeUIA.side_effect = ui

        log = self.exercise(self.lose, install)
        self.verify_stop(log, launches=2, inputs=2, submits=2, pending=True)

    def test_stop_during_native_window_transition(self):
        def transition(_guard, previous, check):
            window = Mock()
            window.window.return_value = previous
            return wait_new_window(
                window, previous, check, clock=lambda: self.now,
                pause=lambda _: self.stop(),
            )

        def install():
            login.wait_new_window.side_effect = transition

        log = self.exercise(self.lose, install, expected=0)
        self.assertIn('WAIT_MAIN HWND_STATE=LOGIN_HWND', log)
        self.verify_stop(log, launches=2, inputs=2, submits=2, pending=True)

    def test_stop_during_main_confirmation_keeps_pending(self):
        def install():
            original = self.ui

            def ui(guard):
                result = original(guard)

                def verify():
                    self.stop()
                    return 88, (91, 88)

                result.authenticated_window.side_effect = verify
                return result

            login.LgeUIA.side_effect = ui
            native.LgeUIA.side_effect = ui

        log = self.exercise(self.lose, install, expected=0)
        self.verify_stop(log, launches=2, inputs=2, submits=2, pending=True)

    def test_stop_after_confirmed_login_keeps_fence_clear(self):
        def install():
            original = login.LoginSession.login

            def login_and_stop(session, *args, **kwargs):
                original(session, *args, **kwargs)
                self.stop()

            self.mock(login.LoginSession, 'login', autospec=True,
                      side_effect=login_and_stop)

        log = self.exercise(self.lose, install, expected=0)
        self.verify_stop(log, launches=2, inputs=2, submits=2, pending=False)
