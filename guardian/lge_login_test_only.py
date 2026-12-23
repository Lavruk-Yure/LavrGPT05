"""G07-05B-05H-06-05-02 TEST_ONLY. Controlled Paper LGE login and recovery.

One hidden password and one AuthFence per invocation. Use passive monitoring,
single recovery or explicitly enabled rate-limited recovery. Each verified
group has its own login attempt. Always close the RAM store on RUN exit.
"""
import argparse
import getpass
import os
import sys
import time
import warnings

from guardian import lge_launch_test_only as launch
from guardian.auth_fence import AuthFence
from guardian.guardian_credentials import LgePasswordStore
from guardian.lge_main_wait_test_only import WINDOW_TRANSIENT, wait_new_window
from guardian.lge_native_auth import LgeUIA, authorize_once, fence_directory
from guardian.lge_passive_session_test_only import PassiveSession, SessionState
from guardian.lge_recovery_run_test_only import prepare_recovery, run_repeated


class LoginSession:
    """Keep the H04 process, identity guard and pinned form through Submit."""

    def __init__(self, controller):
        self.controller = controller
        self.guard = controller.guard
        self.ui = controller.probe.ui
        self.form = controller.signature
        self.attempted = False
        self.input_started = False
        self.dispatched = False
        self.last_reason = None
        self.report_at = 0.0

    def check(self):
        ctl = self.controller
        if (ctl.cancel.is_set() or ctl.state != launch.LaunchState.LOGIN_REQUIRED
                or ctl.guard is not self.guard or self.ui.guard is not self.guard
                or self.form is None or ctl.signature != self.form
                or ctl.process.pid != self.guard.parent.target.pid
                or ctl.process.poll() is not None or ctl.permit() is not True):
            raise RuntimeError('LGE_CONTEXT_LOST')
        self.guard.verify()
        if ctl.cancel.is_set() or ctl.process.poll() is not None:
            raise RuntimeError('LGE_CONTEXT_LOST')

    def signature(self):
        self.check()
        if self.ui.signature() != self.form:
            raise RuntimeError('LGE_FORM_CHANGED')
        self.check()
        return self.form

    def set_password(self, form, store, fence):
        if self.input_started or self.signature() != form:
            raise RuntimeError('LGE_INPUT_DENIED')
        print('TEST_ONLY INPUT_STARTED FENCE_PENDING', flush=True)
        self.check()
        self.input_started = True
        self.ui.set_password(form, store, fence)
        print('TEST_ONLY INPUT_COMPLETED', flush=True)

    def clear_password(self, form, fence):
        # Only cleanup on the original verified form, never after dispatch.
        if self.input_started and not self.dispatched and form == self.form:
            self.guard.verify()
            self.ui.clear_password(form, fence)

    def submit(self, form, fence):
        if self.dispatched or not self.input_started:
            raise RuntimeError('LGE_SUBMIT_DENIED')
        try:
            if self.signature() != form or not fence.pending():
                raise RuntimeError('LGE_FORM_CHANGED')
            self.check()
        except (Exception, KeyboardInterrupt):
            # authorize_once has already entered its Submit branch.
            self.clear_password(form, fence)
            raise
        self.dispatched = True
        self.ui.submit(form, fence)
        print('TEST_ONLY SUBMIT_RETURNED VERIFY_UI', flush=True)
        # Wait for the native transition before asking UIA for a new root.
        wait_new_window(self.guard, self.form.hwnd, self.check)
        self.check()
        self.ui = LgeUIA(self.guard)
        self.check()
        print('TEST_ONLY MAIN_UIA_READY VERIFY_TWICE', flush=True)

    def authenticated_window(self):
        self.check()
        try:
            window = self.ui.authenticated_window()
        except RuntimeError as exc:
            if str(exc) not in WINDOW_TRANSIENT and str(exc) != 'UIA_ROOT_NOT_READY':
                raise
            self.check()
            self.ui = LgeUIA(self.guard)
            window = None
            reason = 'ROOT_TRANSITION'
        else:
            if window is None:
                reason = 'NOT_MAIN'
            elif window[0] == self.form.hwnd:
                reason = 'LOGIN_HWND'
                window = None
            else:
                reason = 'MAIN_CANDIDATE'
        self.check()
        if self.last_reason != reason or time.monotonic() >= self.report_at:
            print(f'TEST_ONLY VERIFY_MAIN STATE={reason}', flush=True)
            self.report_at = time.monotonic() + 5
            self.last_reason = reason
        return window

    def login(self, store, fence, *, permitted=False):
        if self.attempted or permitted is not True:
            raise RuntimeError('LGE_AUTH_DENIED')
        self.attempted = True
        self.check()
        authorize_once(self, self.guard, store, fence, permitted=True)
        if fence.pending():
            raise RuntimeError('LGE_PENDING')


def read_password(store):
    if (os.name != 'nt' or not sys.stdin.isatty()
            or sys.stdin is not sys.__stdin__):
        raise RuntimeError('CONSOLE_REQUIRED')
    with warnings.catch_warnings():
        warnings.simplefilter('error', getpass.GetPassWarning)
        buf = bytearray(getpass.getpass('LGE password (hidden): '), 'utf-8')
    try:
        if not buf or 0 in buf:
            raise RuntimeError('INVALID_PASSWORD')
        store.put(buf)
    finally:
        buf[:] = bytes(len(buf))


def recover_once(previous, watcher, store, fence, on_recovered_login):
    """Recheck confirmed loss, then spend the only recovery attempt in RUN."""
    controller = prepare_recovery(previous, watcher, store, fence)
    if controller is None:
        return 2
    # Fresh H04 controller requires ABSENT and rechecks immediately before Popen.
    print('TEST_ONLY RECOVERY_ATTEMPT 1/1 RAM_ONLY', flush=True)
    return launch.drive(controller, on_recovered_login)


def run(args):
    """Own the password for this invocation and wipe it on every exit."""
    retain = getattr(args, 'retain_password_for_run', False) is True
    monitor = getattr(args, 'monitor_test_only', False) is True
    recover = getattr(args, 'recover_once_test_only', False) is True
    multiple = getattr(args, 'recover_multiple_test_only', False) is True
    if recover and multiple:
        print('TEST_ONLY RECOVERY_MODE_CONFLICT NO_LAUNCH NO_SUBMIT')
        return 2
    if (recover or multiple) and not (retain and monitor):
        print('TEST_ONLY RECOVERY_REQUIRES_MONITOR_AND_RAM NO_LAUNCH NO_SUBMIT')
        return 2
    if retain and not monitor:
        print('TEST_ONLY MONITOR_REQUIRED NO_LAUNCH NO_SUBMIT')
        return 2
    if not (args.confirm_paper_ready and args.launch_test_only
            and args.authorize_once):
        print('TEST_ONLY EXPLICIT_PERMISSION_REQUIRED NO_SUBMIT')
        return 2
    with AuthFence(fence_directory()) as fence:
        if fence.pending():
            print('TEST_ONLY PENDING OPERATOR_REQUIRED NO_RETRY')
            return 2
        store = LgePasswordStore()
        try:
            def before_launch():
                if fence.pending():
                    raise RuntimeError('LGE_PENDING')
                print('TEST_ONLY WAIT_PASSWORD BEFORE_LAUNCH', flush=True)
                try:
                    read_password(store)
                except KeyboardInterrupt:
                    print('TEST_ONLY INPUT_CANCELLED NO_LAUNCH', flush=True)
                    raise
                if not store.has_password() or fence.pending():
                    raise RuntimeError('LGE_AUTH_NOT_PERMITTED')
                print('TEST_ONLY PASSWORD_READY RAM_ONLY', flush=True)

            def revoke_password():
                """Permanently retire this RUN secret on a latched session fault."""
                store.clear()
                print('TEST_ONLY PASSWORD_CLEARED SESSION_BLOCKED', flush=True)

            def authenticate(controller):
                session = LoginSession(controller)
                session.signature()
                if fence.pending():
                    raise RuntimeError('LGE_PENDING')
                print('TEST_ONLY LOGIN_VERIFIED ONE_ATTEMPT', flush=True)
                session.login(store, fence, permitted=args.authorize_once)
                print('TEST_ONLY AUTHENTICATED_UI FENCE_CLEAR NO_RETRY', flush=True)
                if retain and not store.has_password():
                    raise RuntimeError('LGE_AUTH_NOT_PERMITTED')

            def on_recovered_login(controller):
                # Terminal branch. It has no path back to recover_once.
                authenticate(controller)
                watcher = PassiveSession(controller, fence)
                print('TEST_ONLY RECOVERY_SUCCEEDED 1/1 NO_MORE_RELAUNCH', flush=True)
                for status in watcher.changes(on_session_blocked=revoke_password):
                    print(status.diagnostic(), flush=True)
                    if status.state == SessionState.RECOVERY_REQUIRED:
                        print('TEST_ONLY RECOVERY_LIMIT_REACHED NO_RETRY', flush=True)
                return 0

            def on_login(controller):
                authenticate(controller)
                if not monitor:
                    return 0
                if retain:
                    print('TEST_ONLY PASSWORD_RETAINED RAM_ONLY RUN', flush=True)
                if multiple:
                    return run_repeated(controller, store, fence, authenticate)
                watcher = PassiveSession(controller, fence)
                if retain:
                    if not recover:
                        return watcher.run(on_session_blocked=revoke_password)
                    print('TEST_ONLY RECOVERY_ARMED LIMIT=1', flush=True)
                    for status in watcher.changes(on_session_blocked=revoke_password):
                        lost = status.state == SessionState.RECOVERY_REQUIRED
                        print(status.diagnostic(recovery_enabled=True), flush=True)
                        if lost:
                            return recover_once(
                                controller, watcher, store, fence, on_recovered_login,
                            )
                    return 0
                store.clear()
                print('TEST_ONLY PASSWORD_CLEARED MONITOR_ONLY', flush=True)
                return watcher.run()

            return launch.run(
                args, on_login=on_login, before_launch=before_launch,
            )
        finally:
            store.close()
            if retain:
                print('TEST_ONLY PASSWORD_STORE_CLOSED RUN_END', flush=True)
            if fence.pending():
                print('TEST_ONLY PENDING OPERATOR_REQUIRED NO_RETRY')


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--lge-path', required=True)
    parser.add_argument('--broker-path', required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--confirm-paper-ready', action='store_true')
    parser.add_argument('--launch-test-only', action='store_true')
    parser.add_argument('--authorize-once', action='store_true')
    parser.add_argument('--monitor-test-only', action='store_true',
                        help='Monitor the authorized group until STOP')
    parser.add_argument(
        '--retain-password-for-run', action='store_true',
        help='Keep LGE password in RAM for this monitored RUN only',
    )
    parser.add_argument(
        '--recover-once-test-only', action='store_true',
        help='Permit one additional launch and login after confirmed group loss',
    )
    parser.add_argument(
        '--recover-multiple-test-only', action='store_true',
        help='Allow up to three recoveries in a rolling 15-minute window',
    )
    try:
        return run(parser.parse_args(argv))
    except KeyboardInterrupt:
        print('TEST_ONLY STOPPED NO_KILL NO_RETRY')
        return 130
    except Exception as exc:
        safe = {'FENCE_UNAVAILABLE', 'LGE_CONTEXT_LOST', 'LGE_FORM_CHANGED',
                'LGE_AUTH_OUTCOME_UNKNOWN', 'CONSOLE_REQUIRED', 'INVALID_PASSWORD',
                'LGE_AUTH_NOT_PERMITTED', 'FENCE_STATE_INVALID'}
        code = str(exc) if type(exc) is RuntimeError and str(exc) in safe else (
            type(exc).__name__
        )
        print(f'TEST_ONLY BLOCKED {code} NO_RETRY')
        return 2


if __name__ == '__main__':
    sys.exit(main())
