"""G07-05B-05H-04 TEST_ONLY. Single attempt. Never submit or terminate."""
import argparse
import ntpath
import os
import subprocess
import sys
import time
from pathlib import Path
from enum import StrEnum
from threading import Event

from guardian.guardian_config import executable_key
from guardian.lge_monitor_test_only import GROUP_TIMEOUT, LgeMonitor, State
from guardian.lge_process_group import LgeGroupGuard
from guardian.process_identity import IdentityGuard
from guardian.single_instance import InstanceLock
from guardian.windows_backend import WindowsBackend


class LaunchState(StrEnum):
    IDLE = 'IDLE'
    WAIT_GROUP = 'WAIT_GROUP'
    WAIT_LOGIN = 'WAIT_LOGIN'
    LOGIN_REQUIRED = 'LOGIN_REQUIRED'
    STOPPED = 'STOPPED'
    BLOCKED = 'BLOCKED'
    GROUP_TIMEOUT = 'GROUP_TIMEOUT'
    LOGIN_TIMEOUT = 'LOGIN_TIMEOUT'


class ControlledLaunch:
    """Single-threaded ticks. stop() can be requested from any thread."""

    def __init__(self, monitor: LgeMonitor, permit, probe, *, clock=time.monotonic):
        self.monitor = monitor
        self.permit = permit
        self.probe = probe
        self.clock = clock
        self.cancel = Event()
        self.state = LaunchState.IDLE
        self.process = None
        self.guard = None
        self.deadline = 0.0
        self.signature = None
        self.stage = 'IDLE'
        self.observed = None
        self.members = ()
        self.reason = '-'
        self.exit_code = None
        self.error = None

    def diagnostic(self):
        pid = self.process.pid if self.process is not None else None
        return (f'STAGE={self.stage} OBS={self.observed} OWN_PID={pid} '
                f'MEMBERS={self.members} REASON={self.reason} '
                f'EXIT={self.exit_code} ERROR={self.error}')

    def stop(self):
        self.cancel.set()

    def _set(self, state):
        self.state = LaunchState.STOPPED if self.cancel.is_set() else state
        return self.state

    def tick(self):
        if self.cancel.is_set():
            return self._set(LaunchState.STOPPED)
        if self.state not in (LaunchState.IDLE, LaunchState.WAIT_GROUP,
                              LaunchState.WAIT_LOGIN):
            return self.state
        self.stage = "BROKER_CHECK"
        try:
            if self.permit() is not True or self.cancel.is_set():
                return self._set(LaunchState.BLOCKED)
            self.stage = 'INVENTORY'
            result = self.monitor.poll()
            self.observed = result.state
            self.members = result.members
            self.reason = result.reason or '-'
            if self.cancel.is_set():
                return self._set(LaunchState.STOPPED)
            backend = self.monitor.backend
            path = self.monitor.path
            if self.state == LaunchState.IDLE:
                self.stage = 'PRELAUNCH'
                self.state = LaunchState.BLOCKED
                if (result.state != State.ABSENT or backend.children
                        or backend.allowed != {path} or backend.arguments.get(path)
                        or self.permit() is not True or self.cancel.is_set()):
                    return self._set(LaunchState.BLOCKED)
                self.stage = 'DISPATCH'
                backend.start(path)
                self.deadline = self.clock() + GROUP_TIMEOUT
                self.process, = backend.children
                if executable_key(self.process.args[0]) != path:
                    return self._set(LaunchState.BLOCKED)
                return self._set(LaunchState.WAIT_GROUP)

            self.stage = 'PROCESS_EXIT'
            self.exit_code = self.process.poll()
            if self.exit_code is not None:
                return self._set(LaunchState.BLOCKED)
            if self.state == LaunchState.WAIT_GROUP:
                if self.clock() >= self.deadline:
                    return self._set(LaunchState.GROUP_TIMEOUT)
                if result.state == State.ABSENT:
                    return self.state
                # A child can appear between the two H03 inventory reads.
                # Keep the original deadline and require a fresh verified pair.
                if (result.state == State.UNKNOWN
                        and result.reason == 'UNSTABLE_INVENTORY'
                        and not result.members and not result.replacement
                        and self.guard is None):
                    self.stage = 'GROUP_RESAMPLE'
                    return self._set(LaunchState.WAIT_GROUP)
                self.stage = 'GROUP_OBSERVATION'
                if (result.state not in (State.STARTING, State.PROCESS_READY)
                        or result.members[0][0] != self.process.pid):
                    return self._set(LaunchState.BLOCKED)
                if result.state == State.STARTING:
                    return self.state
                self.stage = 'GROUP_BIND'
                self.guard = LgeGroupGuard(backend, path, api=self.monitor.api)
                if self.clock() >= self.deadline:
                    return self._set(LaunchState.GROUP_TIMEOUT)
                self.deadline = self.clock() + 60
                self.state = LaunchState.WAIT_LOGIN

            self.stage = 'PAIR_COMPARE'
            pair = (self.guard.parent.target, self.guard.child.target)
            if (result.state != State.PROCESS_READY or result.replacement
                    or result.members != tuple((m.pid, m.created) for m in pair)):
                return self._set(LaunchState.BLOCKED)
            if self.clock() >= self.deadline:
                return self._set(LaunchState.LOGIN_TIMEOUT)
            self.stage = 'GROUP_VERIFY'
            self.guard.verify()
            if self.cancel.is_set():
                return self._set(LaunchState.STOPPED)
            self.stage = 'LOGIN_PROBE'
            form = self.probe(self.guard)
            self.stage = 'POST_PROBE_GROUP'
            self.guard.verify()
            if self.clock() >= self.deadline:
                return self._set(LaunchState.LOGIN_TIMEOUT)
            self.stage = 'POST_PROBE_BROKER'
            if self.permit() is not True:
                return self._set(LaunchState.BLOCKED)
            self.stage = 'POST_PROBE_EXIT'
            self.exit_code = self.process.poll()
            if self.exit_code is not None:
                return self._set(LaunchState.BLOCKED)
            if self.clock() >= self.deadline:
                return self._set(LaunchState.LOGIN_TIMEOUT)
            if form is not None and form == self.signature:
                return self._set(LaunchState.LOGIN_REQUIRED)
            self.signature = form
            return self._set(LaunchState.WAIT_LOGIN)
        except (OSError, RuntimeError, ValueError) as exc:
            allowed = {
                'UIA_ROOT_INVALID', 'UIA_CONTROL_INVALID', 'UIA_PATTERN_INVALID',
                'UIA_RUNTIME_ID_MISSING', 'LGE_GROUP_CHANGED', 'LGE_GROUP_INVALID',
                'LGE_PARENT_LINK_INVALID', 'LGE_PARENT_CREATION_INVALID',
                'IDENTITY_QUERY_FAILED', 'PROCESS_NOT_ALIVE', 'FOREIGN_USER',
                'FOREIGN_SESSION', 'TARGET_PATH_MISMATCH', 'LAUNCH_DENIED',
            }
            self.reason = str(exc) if str(exc) in allowed else type(exc).__name__
            self.error = getattr(exc, 'winerror', None)
            if self.error is None:
                self.error = getattr(exc, 'hresult', None)
            return self._set(LaunchState.BLOCKED)


class PaperPermit:
    """Manual Paper READY attestation plus pinned process and owned TCP port."""

    def __init__(self, monitor, broker, port):
        self.monitor = monitor
        self.path = executable_key(broker)
        self.port = port
        self.guard = None

    def __call__(self):
        backend = self.monitor.backend
        names = {'tws.exe', 'ibgateway.exe'}
        rows = [p for p in backend.snapshot()
                if ntpath.basename(p.executable).lower() in names]
        if (len(rows) != 1 or executable_key(rows[0].executable) != self.path
                or backend.session_provider() != backend.session_id
                or rows[0].session_id != backend.session_id):
            return False
        pid = rows[0].pid
        if self.guard is None:
            name = 'TWS' if self.path.endswith('tws.exe') else 'IB_GATEWAY'
            self.guard = IdentityGuard(self.monitor.api, name, self.path, pid)
        return (self.guard.verify().pid == pid
                and backend.listener_status(self.port, pid) == 'LISTENING_OWNED'
                and self.guard.verify().pid == pid)


class LoginProbe:
    """Initialize UIA before launch. Bind once to the verified group."""

    def __init__(self):
        from guardian.lge_native_auth import LgeUIA
        self.ui = LgeUIA(None)

    def __call__(self, guard):
        if self.ui.guard is None:
            self.ui.guard = guard
        if guard is None or self.ui.guard is not guard:
            raise RuntimeError('LGE_GROUP_CHANGED')
        try:
            return self.ui.signature()
        except RuntimeError as exc:
            if str(exc) in {
                'LGE_WINDOW_AMBIGUOUS', 'LGE_WINDOW_CHANGED', 'UIA_ROOT_NOT_READY',
                'LGE_LOGIN_REQUIRED', 'UIA_CONTROL_AMBIGUOUS',
            }:
                return None
            raise


def prepare_launch(controller, before_launch):
    if before_launch is None:
        return True
    if (controller.cancel.is_set() or controller.permit() is not True
            or controller.monitor.poll().state != State.ABSENT):
        return False
    before_launch()
    # tick() and the native launch gate still re-check the inventory.
    return not controller.cancel.is_set()


def make_controller(path, broker, port, *, previous=None, dispatch_guard=None):
    """Fresh process inventory per launch. Keep the original broker and STOP."""
    def launch(command, *, cwd, shell):
        if list(command) != [path] or shell or not permission():
            raise RuntimeError('LAUNCH_DENIED')
        if monitor.inventory_pids() or controller.cancel.is_set():
            raise RuntimeError('LAUNCH_DENIED')
        if dispatch_guard is not None:
            if dispatch_guard() is not True or monitor.inventory_pids():
                raise RuntimeError('LAUNCH_DENIED')
        if controller.cancel.is_set():
            raise RuntimeError('LAUNCH_DENIED')
        return subprocess.Popen(
            command, cwd=cwd, shell=False,
            creationflags=subprocess.CREATE_NEW_PROCESS_GROUP,
        )

    backend = WindowsBackend(
        [path, broker, r'C:\Jts\tws.exe', r'C:\Jts\ibgateway.exe'],
        launch_paths=[path], launcher=launch,
    )
    monitor = LgeMonitor(path, backend=backend)
    if previous is None:
        permission = PaperPermit(monitor, broker, port)
    else:
        permission = previous.permit
        if (dispatch_guard is None or permission.guard is None
                or permission.path != broker or permission.port != port
                or previous.monitor.path != path
                or backend.session_id != previous.monitor.backend.session_id):
            raise RuntimeError('LGE_CONTEXT_LOST')
    controller = ControlledLaunch(monitor, permission, LoginProbe())
    if previous is not None:
        controller.cancel = previous.cancel
    return controller


def drive(controller, on_login):
    """Complete one launch under the caller's instance lock."""
    previous = None
    started = time.monotonic()
    try:
        while True:
            state = controller.tick()
            detail = controller.diagnostic()
            if (state, detail) != previous:
                elapsed = time.monotonic() - started
                print(f'TEST_ONLY {state} NO_SUBMIT T={elapsed:.2f} '
                      f'{detail}', flush=True)
                previous = (state, detail)
            if state not in (LaunchState.WAIT_GROUP, LaunchState.WAIT_LOGIN):
                if state == LaunchState.LOGIN_REQUIRED:
                    return 0 if on_login is None else on_login(controller)
                return 2
            time.sleep(0.3)
    except KeyboardInterrupt:
        controller.stop()
        raise


def run(args, *, on_login=None, before_launch=None):
    if os.name != 'nt' or not args.confirm_paper_ready or not args.launch_test_only:
        raise RuntimeError('EXPLICIT_PERMISSION_REQUIRED')
    path = executable_key(args.lge_path)
    broker = executable_key(args.broker_path)
    if (not Path(path).is_file() or not Path(path).with_name('LGE.conf').is_file()
            or ntpath.basename(broker) not in ('ibgateway.exe', 'tws.exe')
            or not 1 <= args.port <= 65535):
        raise RuntimeError('PATH_CONFIG_OR_PORT_INVALID')
    if ntpath.basename(path) != 'lge.exe':
        raise RuntimeError('LGE_EXE_REQUIRED')
    root = Path(os.environ['LOCALAPPDATA']) / 'LGEGuardian'

    with InstanceLock(root / 'H04_TEST_ONLY.lock'):
        controller = make_controller(path, broker, args.port)
        if not prepare_launch(controller, before_launch):
            print('TEST_ONLY PREFLIGHT_BLOCKED NO_LAUNCH NO_SUBMIT', flush=True)
            return 2
        return drive(controller, on_login)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lge-path', required=True)
    parser.add_argument('--broker-path', required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--confirm-paper-ready', action='store_true')
    parser.add_argument('--launch-test-only', action='store_true')
    args = parser.parse_args()
    try:
        return run(args)
    except KeyboardInterrupt:
        print('TEST_ONLY STOPPED NO_KILL')
        return 130
    except ModuleNotFoundError as exc:
        if (exc.name or '').split('.')[0] == 'comtypes':
            print('TEST_ONLY BLOCKED COMTYPES_REQUIRED NO_RETRY')
        else:
            print('TEST_ONLY BLOCKED DEPENDENCY_MISSING NO_RETRY')
        return 2
    except Exception as exc:
        safe = {'EXPLICIT_PERMISSION_REQUIRED', 'PATH_CONFIG_OR_PORT_INVALID',
                'LGE_EXE_REQUIRED', 'LAUNCH_DENIED'}
        reason = str(exc) if str(exc) in safe else type(exc).__name__
        print(f'TEST_ONLY BLOCKED {reason} NO_RETRY')
        return 2


if __name__ == '__main__':
    sys.exit(main())
