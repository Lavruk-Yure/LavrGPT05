"""G05-20B3: одноразове наскрізне відновлення Paper; TEST_ONLY."""

import argparse
import os
import sys
import tempfile
import time
from pathlib import Path

from guardian.active_auth_executor import (
    TIMEOUT,
    active_command,
    check_isolation,
    exchange_active,
    fence_directory,
    make_active_frame,
)
from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.jab_paper_auth import collect
from guardian.jab_ready_probe import port_snapshot
from guardian.java_access_bridge import login_window, select_target
from guardian.LGE_Guardian import DEFAULT_GATEWAY, DEFAULT_LGE, resolve_profiles
from guardian.native_recovery import (
    EMPTY_PORTS,
    NativeRecoveryAdapter,
    run_worker,
)
from guardian.process_identity import IdentityGuard
from guardian.recovery_cycle import PROFILE, RecoveryCycle
from guardian.windows_backend import WindowsBackend


class SingleLaunchBackend(WindowsBackend):
    """Єдиний дозволений запуск після підтвердження початкового READY."""

    def __init__(self, path, fence, lge):
        super().__init__([path], launch_paths=[path])
        self.fence = fence
        self.lge = lge
        self.armed = False
        self.launch_count = 0

    def start(self, executable):
        if not self.armed or self.launch_count or self.fence.pending():
            raise RuntimeError("LAUNCH_NOT_PERMITTED")
        if self.lge.snapshot() or self.snapshot():
            raise RuntimeError("ISOLATION_REQUIRED")
        if any(self.api.listener_pids(port) for port in (4001, 4002)):
            raise RuntimeError("PORT_CONFLICT")
        self.launch_count += 1
        super().start(executable)


class ActiveRecoveryAdapter:
    """Виконавець для одного власного запуску; fence належить RecoveryCycle."""

    def __init__(self, backend, path, fence, lge, lge_path):
        self.base = NativeRecoveryAdapter(backend, path, fence)
        self.backend = backend
        self.path = path
        self.fence = fence
        self.lge = lge
        self.lge_path = lge_path
        self.submit_count = 0

    def bind(self, pid: int) -> IdentityGuard:
        return self.base.bind(pid)

    def launched_here(self, guard: IdentityGuard) -> bool:
        return self.base.launched_here(guard)

    def observe(self, guard: IdentityGuard) -> Observation:
        # Використати базовий Python, не launcher віртуального середовища.
        target = check_isolation(self.backend, guard, self.path, self.lge)
        if guard.owner_pid != os.getpid():
            raise RuntimeError("OWNER_CHANGED")
        if (
            self.backend.launch_count == 1
            and not self.submit_count
            and self.launched_here(guard)
            and port_snapshot(self.backend, target.pid) == EMPTY_PORTS
        ):
            try:
                login_window(target.pid)
            except RuntimeError:
                # Немає підтвердженої форми: лише очікування, без дій.
                return Observation.STARTING
        exe = getattr(sys, "_base_executable", None) or sys.executable
        command = [
            exe,
            "-m",
            "guardian.native_recovery",
            "--worker",
            "--gateway",
            self.path,
            "--pid",
            str(target.pid),
            "--created",
            str(target.created),
            "--owner-pid",
            str(guard.owner_pid),
            "--owner-created",
            str(guard.owner.created),
        ]
        observed = run_worker(command)
        check_isolation(self.backend, guard, self.path, self.lge)
        return observed

    def submit(self, guard, store) -> bool:
        if self.submit_count or not self.fence.pending():
            raise RuntimeError("SUBMISSION_NOT_PERMITTED")
        if not self.launched_here(guard) or self.backend.launch_count != 1:
            raise RuntimeError("OWN_LAUNCH_REQUIRED")
        target = check_isolation(self.backend, guard, self.path, self.lge)
        if port_snapshot(self.backend, target.pid) != EMPTY_PORTS:
            raise RuntimeError("PORT_CONFLICT")
        self.submit_count += 1
        print("FENCE_PENDING_COMMITTED; WORKER_START", flush=True)
        deadline = time.monotonic() + TIMEOUT
        frame = make_active_frame(store)
        result = exchange_active(
            frame,
            lambda handle: active_command(
                handle, guard, self.path, self.lge_path, self.fence.path
            ),
            deadline,
        )
        check_isolation(self.backend, guard, self.path, self.lge)
        return result == 0


def _loss_preflight(adapter):
    if adapter.lge.snapshot() or adapter.fence.pending():
        raise RuntimeError("PREFLIGHT_BLOCKED")


def _confirm_loss_after_error(backend, adapter, initial, *, reason):
    """Помилка не є доказом втрати: потрібен новий повний inventory."""
    try:
        _loss_preflight(adapter)
        entries = backend.snapshot()
    except OSError:
        raise RuntimeError("LOSS_RECHECK_INVENTORY_FAILED") from None
    if not isinstance(entries, list) or entries:
        raise RuntimeError("LOSS_RECHECK_NOT_EMPTY")
    try:
        owner = initial.api.read(initial.owner_pid)
    except OSError:
        raise RuntimeError("LOSS_RECHECK_OWNER_UNAVAILABLE") from None
    if owner != initial.owner or initial.owner_pid != os.getpid():
        raise RuntimeError("OWNER_CHANGED")
    print(f"LOSS_RECHECK_CONFIRMED; REASON={reason}", flush=True)


def wait_for_loss(
    backend, adapter, initial, *, clock=time.monotonic, pause=time.sleep, timeout=120
):
    """До втрати старого процесу лише inventory; не запускати JAB."""
    deadline = clock() + timeout
    while clock() < deadline:
        _loss_preflight(adapter)
        try:
            entries = backend.snapshot()
        except OSError:
            _confirm_loss_after_error(
                backend, adapter, initial, reason="OLD_INVENTORY_OSERROR"
            )
            return
        if isinstance(entries, list) and not entries:
            return
        if len(entries) != 1 or entries[0].pid != initial.target.pid:
            raise RuntimeError("TARGET_CHANGED")
        try:
            initial.verify()
        except OSError:
            _confirm_loss_after_error(
                backend, adapter, initial, reason="OLD_IDENTITY_OSERROR"
            )
            return
        pause(1)
    raise RuntimeError("OLD_PROCESS_EXIT_TIMEOUT")


def monitor(
    cycle,
    backend,
    adapter,
    initial,
    *,
    clock=time.monotonic,
    pause=time.sleep,
    timeout=300,
):
    """Один recovery; після повторного READY — два пасивні спостереження."""
    deadline = clock() + timeout
    previous = None
    confirmed = 0
    while clock() < deadline:
        if adapter.lge.snapshot():
            raise RuntimeError("LGE_PROCESS_PRESENT")
        result = cycle.tick(authorize_submission=True)
        state = (result.process, result.auth)
        if state != previous:
            print(f"PROCESS={result.process} STATE={result.auth}", flush=True)
            previous = state
        if result.auth in (
            AuthState.OPERATOR_REQUIRED,
            AuthState.BLOCKED,
            AuthState.STOP,
        ) or result.process in (State.CONFLICT, State.EXHAUSTED):
            raise RuntimeError("RECOVERY_BLOCKED")
        if backend.launch_count == 1 and result.auth == AuthState.READY:
            guard = cycle.guard
            if (
                guard is None
                or guard.target == initial
                or not adapter.launched_here(guard)
                or adapter.submit_count != 1
                or adapter.fence.pending()
            ):
                raise RuntimeError("RECOVERY_PROOF_MISSING")
            confirmed += 1
            if confirmed == 2:
                if clock() >= deadline:
                    raise RuntimeError("RECOVERY_TIMEOUT")
                return guard.target.pid
        else:
            confirmed = 0
        pause(1)
    raise RuntimeError("RECOVERY_TIMEOUT")


def smoke(path, lge_path, *, confirmed=False):
    lge = WindowsBackend([lge_path, DEFAULT_LGE])
    with AuthFence(fence_directory()) as fence, CredentialStore() as store:
        if fence.pending() or lge.snapshot():
            raise RuntimeError("PREFLIGHT_BLOCKED")
        backend = SingleLaunchBackend(path, fence, lge)
        adapter = ActiveRecoveryAdapter(backend, path, fence, lge, lge_path)
        initial = adapter.bind(select_target(backend, path).pid)
        if adapter.observe(initial) != Observation.CONNECTED:
            raise RuntimeError("INITIAL_READY_REQUIRED")
        print("G05-20B3 PREFLIGHT_OK; INITIAL_READY; FENCE_PENDING=False")
        if not confirmed:
            print("CHECK_ONLY; launch_actions=0 login_actions=0")
            return 0
        if not sys.stdin.isatty():
            raise RuntimeError("CONSOLE_REQUIRED")
        collect(store)
        if adapter.observe(initial) != Observation.CONNECTED:
            raise RuntimeError("INITIAL_READY_REQUIRED")
        profile = Profile(
            PROFILE,
            path,
            enabled=True,
            auto_recover=True,
            initial_intent=Intent.RUN,
            missing_grace=3,
            startup_grace=60,
            max_attempts=1,
        )
        profiles = {PROFILE: profile}
        with tempfile.TemporaryDirectory(prefix="lge-recovery-smoke-") as folder:
            intents = IntentStore(Path(folder) / "intent.json", profiles)
            core = Guardian(
                profiles,
                intents,
                backend,
                backend.session_id,
                lambda *_args, **_kwargs: None,
                time.monotonic,
            )
            cycle = RecoveryCycle(core, adapter, store, auth_timeout=180, fence=fence)
            first = cycle.tick(authorize_submission=False)
            if (
                first.auth != AuthState.READY
                or cycle.guard is None
                or cycle.guard.target != initial.target
            ):
                raise RuntimeError("INITIAL_READY_REQUIRED")
            old_pid = initial.target.pid
            backend.armed = True
            print(f"ARMED; OLD_PID={old_pid}; CLOSE_GATEWAY_NORMALLY", flush=True)
            try:
                wait_for_loss(backend, adapter, initial)
                print("OLD_PROCESS_LOST", flush=True)
                new_pid = monitor(cycle, backend, adapter, initial.target)
            finally:
                backend.armed = False
                core.set_intent(PROFILE, Intent.STOP)
            print(f"G05-20B3 PASS; OLD_PID={old_pid}; NEW_PID={new_pid}")
            print("STATE=READY; FENCE_PENDING=False; LAUNCHES=1; SUBMITS=1")
            print("TEST_STOPPED; GATEWAY_LEFT_RUNNING; NO_API_HANDSHAKE")
    return 0


_DIAGNOSTIC_CODES = frozenset(
    {
        "PREFLIGHT_BLOCKED",
        "INITIAL_READY_REQUIRED",
        "CONSOLE_REQUIRED",
        "TARGET_CHANGED",
        "OWNER_CHANGED",
        "IDENTITY_CHANGED",
        "IDENTITY_INVALID",
        "FOREIGN_USER",
        "FOREIGN_SESSION",
        "TARGET_PATH_MISMATCH",
        "IDENTITY_QUERY_FAILED",
        "PROCESS_NOT_ALIVE",
        "OLD_PROCESS_EXIT_TIMEOUT",
        "LOSS_RECHECK_INVENTORY_FAILED",
        "LOSS_RECHECK_NOT_EMPTY",
        "LOSS_RECHECK_OWNER_UNAVAILABLE",
        "LGE_PROCESS_PRESENT",
        "RECOVERY_BLOCKED",
        "RECOVERY_PROOF_MISSING",
        "RECOVERY_TIMEOUT",
        "LAUNCH_NOT_PERMITTED",
        "ISOLATION_REQUIRED",
        "PORT_CONFLICT",
        "SUBMISSION_NOT_PERMITTED",
        "OWN_LAUNCH_REQUIRED",
        "TARGET_ABSENT_OR_AMBIGUOUS",
        "FENCE_UNAVAILABLE",
    }
)


def diagnostic_code(exc):
    """Виводити лише відомі службові коди, ніколи довільний текст."""
    if isinstance(exc, KeyboardInterrupt):
        return "OPERATOR_INTERRUPT"
    if isinstance(exc, (RuntimeError, OSError)) and str(exc) in _DIAGNOSTIC_CODES:
        return str(exc)
    if isinstance(exc, OSError):
        return "UNCLASSIFIED_OS_ERROR"
    return "UNCLASSIFIED_ERROR"


def main():
    parser = argparse.ArgumentParser(description="G05-20B3 Paper TEST_ONLY")
    parser.add_argument("--config")
    parser.add_argument("--gateway")
    parser.add_argument("--confirm-isolated-paper-recovery", action="store_true")
    args = parser.parse_args()
    if os.name != "nt":
        return 2
    try:
        profiles, _ = resolve_profiles(args.config, {PROFILE: args.gateway})
        return smoke(
            profiles[PROFILE] or DEFAULT_GATEWAY,
            profiles["LGE"] or DEFAULT_LGE,
            confirmed=args.confirm_isolated_paper_recovery,
        )
    # noinspection PyBroadException
    except (Exception, KeyboardInterrupt) as exc:
        print("G05-20B3 BLOCKED_OR_STOPPED; CHECK_UI; NO_AUTO_RETRY")
        print(f"DIAGNOSTIC={diagnostic_code(exc)}")
        print("IF_PENDING: OPERATOR_REQUIRED; DO_NOT_DELETE_FENCE")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
