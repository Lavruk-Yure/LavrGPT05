"""Явний консольний цикл TWS Paper; один recovery, без broker API."""

import ctypes as c
from ctypes import wintypes as w
import os
import ntpath
import sys
import time

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.jab_paper_auth import read_secret
from guardian.jab_ready_probe import target_windows
from guardian.java_access_bridge import select_target
from guardian.recovery_cycle import RecoveryCycle
from guardian.tws_active_recovery import ActiveTwsRecoveryAdapter, fence_path, valid
from guardian.windows_backend import WindowsBackend

PROFILE = "TWS"
_DIAGNOSTICS = frozenset({
    "WINDOWS_PYTHON_REQUIRED", "CONSOLE_REQUIRED", "ALL_PATHS_REQUIRED",
    "TWS_PATH_INVALID", "TWS_FENCE_UNAVAILABLE", "INHERITED_PENDING_OPERATOR_REQUIRED",
    "INITIAL_READY_REQUIRED", "INPUT_NOT_SUPPORTED", "OWNER_CHANGED",
    "TARGET_CHANGED", "TARGET_ABSENT_OR_AMBIGUOUS", "TARGET_IDENTITY_MISMATCH",
    "OLD_PROCESS_EXIT_TIMEOUT", "OWN_LAUNCH_REQUIRED", "LOGIN_WINDOW_TIMEOUT",
    "RECOVERY_BLOCKED", "RECOVERY_PROOF_MISSING", "RECOVERY_TIMEOUT",
    "LOCAL_STATE_PATH_REQUIRED", "FENCE_UNAVAILABLE", "FENCE_SCHEMA_INVALID",
    "FENCE_STATE_INVALID", "JAB_WORKER_TIMEOUT", "JAB_WORKER_FAILED",
})


def diagnostic(exc):
    if isinstance(exc, FileExistsError):
        return "EXISTING_STATE_DIRECTORY"
    if isinstance(exc, KeyboardInterrupt):
        return "OPERATOR_INTERRUPT"
    if isinstance(exc, RuntimeError) and str(exc) in _DIAGNOSTICS:
        return str(exc)
    return type(exc).__name__


def provision():
    """Лише явна ініціалізація нового каталогу; не ремонтує існуючий fence."""
    directory = fence_path().parent
    directory.mkdir(parents=True, exist_ok=False)
    AuthFence(directory).provision()
    print("TWS_FENCE_PROVISIONED; NO_LAUNCH; NO_SUBMIT")
    return 0


class RecoveryBackend(WindowsBackend):
    """Один власний запуск у межах явно дозволеної сесії."""

    def __init__(self, paths, fence, *, extra_paths=()):
        self.tws = paths[PROFILE]
        super().__init__([*paths.values(), *extra_paths], launch_paths=[self.tws])
        self.fence = fence
        self.launch_count = 0
        self.armed = False

    def start(self, executable):
        if not self.armed or self.launch_count or self.fence.pending():
            raise RuntimeError("LAUNCH_NOT_PERMITTED")
        if self.snapshot():
            raise RuntimeError("ISOLATION_REQUIRED")
        self.launch_count += 1
        super().start(executable)


def collect(store):
    user, password = bytearray(), bytearray()
    try:
        user = read_secret("Paper username (hidden): ")
        password = read_secret("Paper password (hidden): ")
        if not valid(user) or not valid(password):
            raise RuntimeError("INPUT_NOT_SUPPORTED")
        store.put(PROFILE, user, password)
    finally:
        for buffer in (user, password):
            buffer[:] = b"\0" * len(buffer)


def wait_loss(backend, initial, *, clock=time.monotonic, pause=time.sleep):
    deadline = clock() + 120
    while clock() < deadline:
        entries = backend.snapshot()
        if not entries:
            if initial.api.read(initial.owner_pid) != initial.owner:
                raise RuntimeError("OWNER_CHANGED")
            return
        if len(entries) != 1 or entries[0].pid != initial.target.pid:
            raise RuntimeError("TARGET_CHANGED")
        try:
            initial.verify()
        except OSError:
            # Штатне закриття могло статися після snapshot.
            if backend.snapshot():
                raise
            if initial.api.read(initial.owner_pid) != initial.owner:
                raise RuntimeError("OWNER_CHANGED")
            return
        pause(1)
    raise RuntimeError("OLD_PROCESS_EXIT_TIMEOUT")


def is_login_window(pid):
    try:
        windows = target_windows(pid)
    except RuntimeError as exc:
        if str(exc) == "WINDOW_COUNT_INVALID":
            return False
        raise
    if len(windows) != 1:
        return False
    user = c.WinDLL("user32", use_last_error=True)
    title = user.GetWindowTextW
    title.argtypes = [w.HWND, w.LPWSTR, c.c_int]
    title.restype = c.c_int
    buffer = c.create_unicode_buffer(64)
    return title(windows[0], buffer, len(buffer)) > 0 and buffer.value == "Login"


def wait_login(backend, adapter, *, clock=time.monotonic, pause=time.sleep):
    """Очікування появи вікна після власного запуску, без JAB або credentials."""
    deadline = clock() + 90
    while clock() < deadline:
        entries = backend.snapshot()
        if entries:
            target = select_target(backend, adapter.path)
            guard = adapter.bind(target.pid)
            if not adapter.launched_here(guard):
                raise RuntimeError("OWN_LAUNCH_REQUIRED")
            if is_login_window(target.pid):
                guard.verify()
                return
        pause(1)
    raise RuntimeError("LOGIN_WINDOW_TIMEOUT")


def monitor(cycle, backend, adapter, old, *, clock=time.monotonic, pause=time.sleep):
    deadline = clock() + 300
    previous = None
    launched = False
    submits = 0
    while clock() < deadline:
        result = cycle.tick(authorize_submission=True)
        submits += int(result.submitted)
        state = result.process, result.auth
        if state != previous:
            print(f"PROCESS={result.process} STATE={result.auth}", flush=True)
            previous = state
        if result.auth in (AuthState.OPERATOR_REQUIRED, AuthState.BLOCKED,
                           AuthState.STOP) or result.process in (
            State.CONFLICT, State.EXHAUSTED,
        ):
            raise RuntimeError("RECOVERY_BLOCKED")
        if backend.launch_count and not launched:
            launched = True
            wait_login(backend, adapter, clock=clock, pause=pause)
            print("OWN_LOGIN_WINDOW_OBSERVED", flush=True)
        if result.auth == AuthState.READY:
            guard = cycle.guard
            if (backend.launch_count != 1 or submits != 1 or guard is None
                    or guard.target == old or not adapter.launched_here(guard)
                    or adapter.fence.pending() or clock() >= deadline):
                raise RuntimeError("RECOVERY_PROOF_MISSING")
            print(f"OLD_PID={old.pid} NEW_PID={guard.target.pid} STATE=READY")
            print("FENCE_PENDING=False; LAUNCHES=1; SUBMITS=1; NO_API_HANDSHAKE")
            return 0
        pause(1)
    raise RuntimeError("RECOVERY_TIMEOUT")


def run(paths):
    """Початковий READY зовнішній; тільки новий власний процес авторизується."""
    if os.name != "nt" or getattr(sys, "frozen", False):
        raise RuntimeError("WINDOWS_PYTHON_REQUIRED")
    if not sys.stdin.isatty():
        raise RuntimeError("CONSOLE_REQUIRED")
    if set(paths) != {PROFILE, "IB_GATEWAY", "LGE"} or not all(paths.values()):
        raise RuntimeError("ALL_PATHS_REQUIRED")
    if ntpath.basename(paths[PROFILE]).casefold() != "tws.exe":
        raise RuntimeError("TWS_PATH_INVALID")
    from guardian.LGE_Guardian import DEFAULT_GATEWAY, DEFAULT_LGE
    path = fence_path()
    if not path.is_file():
        raise RuntimeError("TWS_FENCE_UNAVAILABLE")
    with AuthFence(path.parent) as fence, CredentialStore() as store:
        if fence.pending():
            raise RuntimeError("INHERITED_PENDING_OPERATOR_REQUIRED")
        backend = RecoveryBackend(
            paths, fence, extra_paths=(DEFAULT_GATEWAY, DEFAULT_LGE),
        )
        adapter = ActiveTwsRecoveryAdapter(
            backend, paths[PROFILE], fence, gateway=paths["IB_GATEWAY"],
            lge=paths["LGE"], allow_submit=True,
        )
        initial = adapter.bind(select_target(backend, paths[PROFILE]).pid)
        profile = Profile(PROFILE, paths[PROFILE], enabled=True, auto_start=False,
                          auto_recover=True, initial_intent=Intent.STOP,
                          missing_grace=3, max_attempts=1)
        profiles = {PROFILE: profile}
        intents = IntentStore(fence.path.parent / "intent.json", profiles)
        core = Guardian(profiles, intents, backend, backend.session_id,
                        lambda *_a, **_kw: None, time.monotonic)
        core.set_intent(PROFILE, Intent.RUN)
        cycle = RecoveryCycle(core, adapter, store, fence=fence, profile=PROFILE)
        try:
            if (cycle.tick().auth != AuthState.READY or cycle.guard is None
                    or cycle.guard.target != initial.target):
                raise RuntimeError("INITIAL_READY_REQUIRED")
            print("INITIAL_READY; ENTER_PAPER_CREDENTIALS", flush=True)
            collect(store)
            if (cycle.tick().auth != AuthState.READY or cycle.guard is None
                    or cycle.guard.target != initial.target):
                raise RuntimeError("INITIAL_READY_REQUIRED")
            print("INITIAL_READY; CLOSE_TWS_NORMALLY_NOW", flush=True)
            wait_loss(backend, initial)
            backend.armed = True
            return monitor(cycle, backend, adapter, initial.target)
        finally:
            backend.armed = False
            core.set_intent(PROFILE, Intent.STOP)
