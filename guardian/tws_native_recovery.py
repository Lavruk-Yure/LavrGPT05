"""G06-31E3A: нативне спостереження TWS у дочірньому процесі.

Submit вимкнено. READY означає PRIMARY_CONNECTED, не API handshake.
Дозволені UI-дії спостереження: DATA та Close у Connections.
"""

import argparse
import contextlib
import os
import sys
from pathlib import Path

from guardian.auth_state_machine import Observation
from guardian.jab_paper_auth import PaperJAB
from guardian.jab_ready_probe import target_windows
from guardian.java_access_bridge import STATES, _decode
from guardian.native_recovery import (
    NativeRecoveryAdapter, TWS_QUIET_FLAG, diagnostic_fields, verify_target,
)
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.tws_form import Control, FORM_CANDIDATE, check_form
from guardian import tws_ready_probe as ready
from guardian.windows_backend import WindowsBackend
from guardian.recovery_worker_context import add_worker_context, worker_context

PROFILE = "TWS"
REQUIRED = frozenset({"editable", "enabled", "focusable", "showing", "visible"})
BUTTON_ROLES = frozenset({"toggle button", "push button", "check box"})


def read_login(api, hwnd):
    """Лише метадані кнопок і ролі полів, без читання їхніх значень."""
    controls, fields = [], []
    count = 0
    vm, root = api.root(hwnd)

    def visit(ref, depth):
        nonlocal count
        try:
            count += 1
            if count > 4096 or depth > 40:
                raise RuntimeError("TREE_LIMIT")
            info = api.info(vm, ref)
            role, states = ready.meta(info)
            if role in BUTTON_ROLES:
                controls.append(Control(
                    _decode(info.name), role, frozenset(STATES & states),
                    bool(info.accessibleAction),
                ))
            if "editable" in states and "showing" in states:
                fields.append((role, REQUIRED <= states))
            if not 0 <= info.childrenCount <= 4096:
                raise RuntimeError("CHILD_COUNT_INVALID")
            for index in range(info.childrenCount):
                child = api.child(vm, ref, index)
                if not child:
                    raise RuntimeError("CHILD_UNAVAILABLE")
                visit(child, depth + 1)
        finally:
            api.release(vm, ref)

    visit(root, 0)
    return tuple(controls), tuple(fields)


def observe_window(api, verify):
    initial = verify()
    if len(initial) != 1:
        return Observation.UNKNOWN
    hwnd = next(iter(initial))
    with ready.scan(api, hwnd, "data") as (_vm, _refs, markers, _labels):
        authenticated = ready.authenticated(markers)
    verify(initial)
    if authenticated:
        counters = {"data": 0, "close": 0}
        # Протокол worker: stdout лише фіксований Observation.
        with contextlib.redirect_stdout(sys.stderr):
            status = ready.probe(api, verify, counters)
        if status == "connected":
            return Observation.CONNECTED
        if status == "disconnected":
            return Observation.DISCONNECTED
        raise RuntimeError("PRIMARY_STATUS_UNKNOWN")
    controls, fields = read_login(api, hwnd)
    verify(initial)
    if check_form(controls, fields) == FORM_CANDIDATE:
        return Observation.LOGIN
    return Observation.UNKNOWN


def observe_paper_ui(api, verify):
    """G07-05B-05G-19: тільки Paper UI, без читання Primary або click."""
    initial = verify()
    if len(initial) != 1:
        return Observation.UNKNOWN
    hwnd = next(iter(initial))
    with ready.scan(api, hwnd, "data") as (_vm, refs, markers, _labels):
        confirmed = ready.authenticated(markers) and len(refs) == 1
    verify(initial)
    return (Observation.PAPER_UI_AUTHENTICATED if confirmed
            else Observation.UNKNOWN)


class NativeTwsRecoveryAdapter(NativeRecoveryAdapter):
    """Спільний контракт recovery, TWS worker, без активної авторизації."""

    def bind(self, pid):
        self.fence.pending()
        guard = IdentityGuard(self.api, PROFILE, self.path, pid)
        verify_target(self.backend, guard, self.path)
        return guard

    def observe(self, guard, *, quiet=False):
        pending = self.fence.pending()
        if quiet and pending:
            raise RuntimeError("QUIET_TWS_READY_REQUIRED")
        if guard.profile != PROFILE or guard.owner_pid != os.getpid():
            raise RuntimeError("OWNER_OR_PROFILE_CHANGED")
        target = verify_target(self.backend, guard, self.path)
        command = [
            getattr(sys, "_base_executable", None) or sys.executable,
            "-m", "guardian.tws_native_recovery",
            "--tws", self.path,
            "--pid", str(target.pid),
            "--created", str(target.created),
            "--owner-pid", str(guard.owner_pid),
            "--owner-created", str(guard.owner.created),
        ]
        if quiet:
            command.append(TWS_QUIET_FLAG)
        observed = self.runner(command)
        verify_target(self.backend, guard, self.path)
        if not isinstance(observed, Observation):
            raise RuntimeError("JAB_WORKER_PROTOCOL")
        return observed


def worker(args, *, observer=None):
    if args.owner_pid != os.getppid():
        raise RuntimeError("OWNER_CHANGED")
    api = WindowsIdentityAPI()
    backend = WindowsBackend([args.tws])
    guard = IdentityGuard(
        api, PROFILE, args.tws, args.pid, owner_pid=args.owner_pid,
    )
    own = api.read(os.getpid())
    if (own.sid != guard.owner.sid or own.session_id != guard.owner.session_id
            or guard.owner.created != args.owner_created
            or guard.target.created != args.created):
        raise RuntimeError("IDENTITY_CHANGED")

    coexist = worker_context(args, guard, backend, api)

    def identity():
        if coexist is not None:
            coexist()
        verify_target(backend, guard, args.tws)

    def verify(expected=None):
        identity()
        windows = frozenset(target_windows(args.pid))
        if expected is not None and windows != expected:
            raise RuntimeError("WINDOW_CONTEXT_CHANGED")
        identity()
        return windows

    if getattr(args, "test_quiet_paper_ui", False):
        if coexist is None or observer is not None:
            raise RuntimeError("COEXISTENCE_CONTEXT_REQUIRED")
        observer = observe_paper_ui
    if observer is None:
        observer = observe_window
    verify()
    dll = Path(args.tws).parent / "jre/bin/windowsaccessbridge-64.dll"
    bridge = PaperJAB(dll, profile=PROFILE)
    return observer(bridge, verify)


def main():
    parser = argparse.ArgumentParser(description="TWS observation worker")
    parser.add_argument("--tws", required=True)
    for name in ("pid", "created", "owner-pid", "owner-created"):
        parser.add_argument(f"--{name}", type=int, required=True)
    add_worker_context(parser)
    parser.add_argument(TWS_QUIET_FLAG, action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        return 2
    try:
        print(worker(args).value, flush=True)
        return 0
    # noinspection PyBroadException
    except (Exception, KeyboardInterrupt) as exc:
        if args.test_coexistence is not None:
            fields = diagnostic_fields(exc, tws_ready=True)
            print(f"JAB_WORKER_DIAG; {fields}", flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
