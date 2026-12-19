"""G05-20B2A: нативний адаптер спостереження; авторизацію не активовано."""

import argparse
import ntpath
import os
import re
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from pathlib import Path

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation, classify, status_rows
from guardian.guardian_config import Intent, IntentStore, Profile, executable_key
from guardian.guardian_core import Guardian
from guardian.guardian_credentials import CredentialStore
from guardian.jab_paper_auth import preflight
from guardian.jab_ready_probe import port_snapshot, probe_tree, target_windows
from guardian.java_access_bridge import NativeJAB, discover, select_target
from guardian.LGE_Guardian import DEFAULT_GATEWAY, resolve_profiles
from guardian.process_identity import (
    IDENTITY_QUERY_OPERATIONS, IdentityGuard, WindowsIdentityAPI,
)
from guardian.recovery_cycle import PROFILE, RecoveryCycle
from guardian.windows_backend import WindowsBackend
from guardian.recovery_worker_context import add_worker_context, worker_context

EMPTY_PORTS = ("NOT_LISTENING", "NOT_LISTENING")
WORKER_TIMEOUT = 60
TWS_QUIET_FLAG = "--test-quiet-paper-ui"


# G07-05B-05D-07 TEST_ONLY: окремий канал діагностики. Ці коди
# НЕ є дозволом на recovery; класифікація confirm_ready_exit не змінюється.
_DIAG_CODES = frozenset({
    "BROKER_ALREADY_PRESENT", "BROKER_CONTEXT_CONFLICT",
    "BROKER_GUARD_REQUIRED", "BROKER_IDENTITY_MISMATCH",
    "CHILD_COUNT_INVALID", "CHILD_UNAVAILABLE", "COEXISTENCE_CONTEXT_REQUIRED",
    "COEXISTENCE_INVENTORY_CHANGED", "COEXISTENCE_INVENTORY_INVALID",
    "COEXISTENCE_PATH_MISMATCH", "CONTEXT_INFO_FAILED", "CONTEXT_REFRESH_DENIED",
    "FENCE_UNAVAILABLE", "FOREIGN_SESSION", "FOREIGN_USER",
    "IDENTITY_CHANGED", "IDENTITY_INVALID", "IDENTITY_QUERY_FAILED",
    "INVALID_PID", "JAB_DLL_HASH_MISMATCH", "JAB_QUIT", "JAB_ROOT_TIMEOUT",
    "JAB_WORKER_FAILED", "JAB_WORKER_PROTOCOL", "JAB_WORKER_TIMEOUT",
    "LGE_GROUP_CHANGED", "LGE_GROUP_INVALID", "LGE_OWNER_CHANGED",
    "LGE_PARENT_CREATION_INVALID", "LGE_PARENT_LINK_INVALID", "LGE_PATH_CONFLICT",
    "LGE_STAMP_CHANGED", "LGE_STAMP_INVALID", "LGE_WINDOW_AMBIGUOUS",
    "LGE_WINDOW_CHANGED", "LOGIN_WINDOW_ABSENT_OR_AMBIGUOUS",
    "OWNER_CHANGED", "OWNER_IDENTITY_INVALID", "PORT_STATUS_UNKNOWN",
    "PROCESS_NOT_ALIVE", "ROOT_UNAVAILABLE", "SESSION_CHANGED",
    "TARGET_ABSENT_OR_AMBIGUOUS", "TARGET_CHANGED",
    "TARGET_IDENTITY_MISMATCH", "TARGET_PATH_MISMATCH", "TREE_LIMIT",
    "WINDOW_COUNT_INVALID", "WINDOW_CONTEXT_CHANGED",
})
# G07-05B-05G-11 TEST_ONLY: окремі коди пасивного TWS READY.
_TWS_DIAG_CODES = frozenset({
    "ACTION_INVALID", "AUTHENTICATED_UI_CHANGED", "AUTHENTICATED_UI_REQUIRED",
    "BUTTON_AMBIGUOUS", "BUTTON_CHANGED", "CLICK_OUTCOME_UNKNOWN",
    "DIALOG_CHANGED", "INITIAL_WINDOW_COUNT_INVALID", "PRIMARY_AMBIGUOUS",
    "PRIMARY_STATUS_AMBIGUOUS", "PRIMARY_STATUS_UNKNOWN", "REPEAT_BLOCKED",
    "UNEXPECTED_WINDOW_CHANGE", "WINDOW_TIMEOUT",
})
_DIAG_TYPES = frozenset({
    "RuntimeError", "OSError", "PermissionError", "ValueError", "TypeError",
    "ImportError", "ModuleNotFoundError", "AttributeError", "TimeoutError",
    "KeyboardInterrupt", "AssertionError", "KeyError", "FileNotFoundError",
})
_DIAG_MODULES = frozenset({
    "native_recovery", "recovery_native_session", "recovery_coexistence",
    "recovery_worker_context", "lge_process_group", "windows_backend",
    "process_monitor", "process_identity", "java_access_bridge",
    "jab_ready_probe", "jab_paper_auth", "auth_state_machine", "auth_fence",
    "tws_native_recovery", "tws_ready_probe", "guardian_config",
})


def _identity_query_fields(operation, pid, last_error):
    """Лише назви відомих API та два обмежені числові поля."""
    if (type(operation) is not str or operation not in IDENTITY_QUERY_OPERATIONS
            or type(pid) is not int or not 0 < pid <= 0xFFFFFFFF
            or type(last_error) is not int or not 0 <= last_error <= 0xFFFFFFFF):
        return None
    return f"; API={operation}; QUERY_PID={pid}; WINERROR={last_error}"


def diagnostic_fields(exc, *, tws_ready=False):
    """Повертає тільки фіксовані коди та номер рядка відомого модуля."""
    error_type = type(exc).__name__
    if error_type not in _DIAG_TYPES:
        error_type = "OTHER"
    code = "OTHER"
    codes = _DIAG_CODES | _TWS_DIAG_CODES if tws_ready else _DIAG_CODES
    if len(exc.args) == 1 and type(exc.args[0]) is str and exc.args[0] in codes:
        code = exc.args[0]
    site, line = "OTHER", 0
    tb = exc.__traceback__
    while tb is not None:
        name = ntpath.basename(tb.tb_frame.f_code.co_filename)
        module = name.removesuffix(".py")
        if name.endswith(".py") and module in _DIAG_MODULES:
            site, line = module, tb.tb_lineno
        tb = tb.tb_next
    if not 1 <= line <= 99999:
        site, line = "OTHER", 0
    fields = f"TYPE={error_type}; CODE={code}; SITE={site}; LINE={line}"
    query = getattr(exc, "_identity_query", None)
    if (error_type == "OSError" and code == "IDENTITY_QUERY_FAILED"
            and type(query) is tuple and len(query) == 3):
        suffix = _identity_query_fields(*query)
        if suffix is not None:
            fields += suffix
    return fields


def _validated_worker_diag(output, *, tws_ready=False):
    """Не ретранслює довільний stdout, навіть коли worker завершився помилкою."""
    prefix = b"JAB_WORKER_DIAG; "
    records = [line for line in output.splitlines() if line.startswith(prefix)]
    if len(records) != 1 or len(records[0]) > 256:
        return None
    match = re.fullmatch(
        rb"JAB_WORKER_DIAG; TYPE=([A-Za-z]+); CODE=([A-Z_0-9]+); "
        rb"SITE=([A-Za-z_0-9]+); LINE=(0|[1-9][0-9]{0,4})"
        rb"(?:; API=([A-Z_]+); QUERY_PID=([1-9][0-9]{0,9}); "
        rb"WINERROR=(0|[1-9][0-9]{0,9}))?",
        records[0],
    )
    if match is None:
        return None
    error_type, code, site, line = (
        part.decode("ascii") for part in match.groups()[:4]
    )
    codes = _DIAG_CODES | _TWS_DIAG_CODES if tws_ready else _DIAG_CODES
    if (error_type not in _DIAG_TYPES | {"OTHER"}
            or code not in codes | {"OTHER"}
            or site not in _DIAG_MODULES | {"OTHER"}
            or (site == "OTHER") != (line == "0")):
        return None
    fields = f"TYPE={error_type}; CODE={code}; SITE={site}; LINE={line}"
    operation, pid, last_error = match.groups()[4:]
    if operation is not None:
        if error_type != "OSError" or code != "IDENTITY_QUERY_FAILED":
            return None
        suffix = _identity_query_fields(
            operation.decode("ascii"), int(pid), int(last_error)
        )
        if suffix is None:
            return None
        fields += suffix
    return fields


def _tws_ready_attempts(stderr):
    """Виводимо лише кількість відомих маркерів спроб, не текст stderr."""
    lines = (stderr or b"").splitlines()
    data = lines.count(b"DATA_CLICK_ATTEMPTED")
    close = lines.count(b"CLOSE_CLICK_ATTEMPTED")
    print(f"TWS_READY_WORKER_ACTIONS; DATA_CLICK_ATTEMPTS={data}; "
          f"CLOSE_CLICK_ATTEMPTS={close}", flush=True)


def run_worker(command, *, timeout=WORKER_TIMEOUT) -> Observation:
    """READ_ONLY worker; фіксований статус, TEST_ONLY — діагностика відмови."""
    test_context = "--test-coexistence" in command
    tws_ready = test_context and "guardian.tws_native_recovery" in command
    quiet_tws = tws_ready and TWS_QUIET_FLAG in command
    if TWS_QUIET_FLAG in command and not quiet_tws:
        raise RuntimeError("JAB_WORKER_PROTOCOL")
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE if tws_ready else subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        if tws_ready:
            _tws_ready_attempts(exc.stderr)
            print("TWS_READY_WORKER_DIAG; CODE=JAB_WORKER_TIMEOUT", flush=True)
        raise RuntimeError("JAB_WORKER_TIMEOUT") from None
    if result.returncode != 0:
        if tws_ready:
            _tws_ready_attempts(result.stderr)
            fields = _validated_worker_diag(result.stdout, tws_ready=True)
            if fields is None:
                fields = "STATUS=NO_STRUCTURED_DIAG"
            print(f"TWS_READY_WORKER_DIAG; {fields}; "
                  f"RETURN_CODE={result.returncode}", flush=True)
        elif "guardian.native_recovery" in command and test_context:
            fields = _validated_worker_diag(result.stdout)
            if fields is None:
                fields = "STATUS=NO_STRUCTURED_DIAG"
            print(f"JAB_WORKER_DIAG; {fields}; RETURN_CODE={result.returncode}",
                  flush=True)
        raise RuntimeError("JAB_WORKER_FAILED")
    for observation in Observation:
        if result.stdout.strip() != observation.value.encode("ascii"):
            continue
        if quiet_tws:
            lines = (result.stderr or b"").splitlines()
            if (observation not in (Observation.PAPER_UI_AUTHENTICATED,
                                    Observation.UNKNOWN)
                    or b"DATA_CLICK_ATTEMPTED" in lines
                    or b"CLOSE_CLICK_ATTEMPTED" in lines):
                break
        elif observation == Observation.PAPER_UI_AUTHENTICATED:
            break
        return observation
    if tws_ready:
        _tws_ready_attempts(result.stderr)
        print("TWS_READY_WORKER_DIAG; CODE=JAB_WORKER_PROTOCOL", flush=True)
    raise RuntimeError("JAB_WORKER_PROTOCOL")


def verify_target(backend, guard, path):
    """Перевірити повний inventory та ідентичність з обох боків запиту."""
    target = guard.verify()
    current = select_target(backend, path)
    if current.pid != target.pid or current.session_id != target.session_id:
        raise RuntimeError("TARGET_CHANGED")
    return guard.verify()


class NativeRecoveryAdapter:
    """Нативне спостереження та доказ власного запуску, без submit."""

    def __init__(
        self,
        backend,
        path,
        fence,
        *,
        api=None,
        runner: Callable[..., Observation] = run_worker,
    ):
        self.backend = backend
        self.path = path
        self.fence = fence
        self.api = WindowsIdentityAPI() if api is None else api
        self.runner: Callable[..., Observation] = runner
        # Відсутнє/закрите сховище не допускає native adapter.
        self.fence.pending()

    def bind(self, pid: int) -> IdentityGuard:
        """Прив'язати процес до SID, сеансу та часу створення."""
        self.fence.pending()
        guard = IdentityGuard(self.api, PROFILE, self.path, pid)
        verify_target(self.backend, guard, self.path)
        return guard

    def launched_here(self, guard: IdentityGuard) -> bool:
        """Прийнятий зовнішній процес не стає власним запуском."""
        target = verify_target(self.backend, guard, self.path)
        candidates = [
            child
            for child in self.backend.children
            if child.pid == target.pid
            and child.poll() is None
            and executable_key(child.args[0]) == executable_key(self.path)
        ]
        verify_target(self.backend, guard, self.path)
        return len(candidates) == 1 and candidates[0].poll() is None

    def observe(self, guard: IdentityGuard) -> Observation:
        """Не передавати SID, облікові дані або довільний UI-текст."""
        self.fence.pending()
        target = verify_target(self.backend, guard, self.path)
        if guard.owner_pid != os.getpid():
            raise RuntimeError("OWNER_CHANGED")
        command = [
            getattr(sys, "_base_executable", None) or sys.executable,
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
        observed = self.runner(command)
        verify_target(self.backend, guard, self.path)
        if not isinstance(observed, Observation):
            raise RuntimeError("JAB_WORKER_PROTOCOL")
        return observed

    @staticmethod
    def submit(_guard: IdentityGuard, _store: CredentialStore) -> bool:
        """До приймання native worker будь-який submit заборонено."""
        raise RuntimeError("NATIVE_SUBMISSION_NOT_ENABLED")


def observe_window(backend, guard, path, hwnd, api, verify) -> Observation:
    """Розрізнити статус Gateway і Paper-форму без читання значень полів."""
    target = verify_target(backend, guard, path)
    verify()
    before = port_snapshot(backend, target.pid)
    vm, root = api.root(hwnd)
    _, hits = probe_tree(api, vm, root)
    verify()
    after = port_snapshot(backend, target.pid)
    observed = classify(status_rows(hits), before, after)
    if observed != Observation.UNKNOWN:
        verify()
        return observed
    visible = [hit for hit in hits if hit[5]]
    if before != EMPTY_PORTS or after != EMPTY_PORTS:
        return Observation.UNKNOWN
    if any(hit[1] == "dialog" or hit[2] == "live log in" for hit in visible):
        return Observation.UNKNOWN
    if not any(hit[2] == "paper log in" for hit in visible):
        return Observation.UNKNOWN
    verify()
    vm, root = api.root(hwnd)

    def check_form(_metadata, refs):
        preflight(api, vm, refs, verify)

    discover(api, vm, root, on_controls=check_form)
    verify()
    if port_snapshot(backend, target.pid) != EMPTY_PORTS:
        return Observation.UNKNOWN
    verify()
    # LOGIN не є доказом порожнечі полів. Дій у B2A немає.
    return Observation.LOGIN


def worker(args) -> Observation:
    """Пасивний дочірній процес, прив'язаний до фактичного parent/target."""
    if args.owner_pid != os.getppid():
        raise RuntimeError("OWNER_CHANGED")
    api = WindowsIdentityAPI()
    backend = WindowsBackend([args.gateway])
    guard = IdentityGuard(
        api,
        PROFILE,
        args.gateway,
        args.pid,
        owner_pid=args.owner_pid,
    )
    own = api.read(os.getpid())
    if (
        own.sid != guard.owner.sid
        or own.session_id != guard.owner.session_id
        or guard.owner.created != args.owner_created
        or guard.target.created != args.created
    ):
        raise RuntimeError("IDENTITY_CHANGED")
    coexist = worker_context(args, guard, backend, api)

    def identity():
        if coexist is not None:
            coexist()
        return verify_target(backend, guard, args.gateway)

    identity()
    try:
        windows = target_windows(args.pid)
    except RuntimeError:
        return Observation.UNKNOWN
    if len(windows) != 1:
        return Observation.UNKNOWN

    def verify():
        identity()
        if target_windows(args.pid) != windows:
            raise RuntimeError("TARGET_CHANGED")

    dll = Path(args.gateway).parent / "jre" / "bin" / "windowsaccessbridge-64.dll"
    bridge = NativeJAB(dll)
    return observe_window(backend, guard, args.gateway, windows[0], bridge, verify)


def smoke(path):
    """Реальний RecoveryCycle, але без запуску, credentials та авторизації."""
    backend = WindowsBackend([path])  # launch_paths навмисно порожній.
    profile = Profile(PROFILE, path, enabled=True, initial_intent=Intent.RUN)
    profiles = {PROFILE: profile}
    with tempfile.TemporaryDirectory(prefix="lge-guardian-readonly-") as folder:
        directory = Path(folder)
        fence = AuthFence(directory)
        fence.provision()
        with fence, CredentialStore() as credentials:
            intents = IntentStore(directory / "intent.json", profiles)
            core = Guardian(
                profiles,
                intents,
                backend,
                backend.session_id,
                lambda *_args, **_kwargs: None,
                time.monotonic,
            )
            adapter = NativeRecoveryAdapter(backend, path, fence)
            cycle = RecoveryCycle(core, adapter, credentials, fence=fence)
            result = cycle.tick(authorize_submission=False)
            print("G05-20B2A READ_ONLY; LAUNCH_DISABLED; SUBMIT_DISABLED")
            if cycle.guard is not None:
                target = verify_target(backend, cycle.guard, path)
                print(f"PID={target.pid} SESSION={target.session_id}")
                print("IDENTITY_STABLE=True")
                print(f"LAUNCHED_HERE={adapter.launched_here(cycle.guard)}")
            print(f"PROCESS={result.process} STATE={result.auth}")
            print(f"FENCE_PENDING={fence.pending()} TEMPORARY_FENCE=True")
            print("PASSIVE_ONLY; ACCOUNT_MODE_NOT_VERIFIED; NO_API_HANDSHAKE")
            print("launch_actions=0 submit_actions=0 broker_requests=0")
            return 0 if result.auth == AuthState.READY else 3


def main():
    parser = argparse.ArgumentParser(description="G05-20B2A READ_ONLY native worker")
    parser.add_argument("--config")
    parser.add_argument("--gateway")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    for name in ("pid", "created", "owner-pid", "owner-created"):
        parser.add_argument(f"--{name}", type=int, help=argparse.SUPPRESS)
    add_worker_context(parser)
    args = parser.parse_args()
    if os.name != "nt":
        print("G05-20B2A BLOCKED: WINDOWS_REQUIRED")
        return 2
    try:
        if args.worker:
            print(worker(args).value, flush=True)
            return 0
        if args.test_coexistence is not None:
            return 2
        profiles, _ = resolve_profiles(args.config, {PROFILE: args.gateway})
        return smoke(profiles[PROFILE] or DEFAULT_GATEWAY)
    except (Exception, KeyboardInterrupt) as exc:
        # Межа процесу: не виводити довільний текст помилки або UI.
        if args.worker and args.test_coexistence is not None:
            print(f"JAB_WORKER_DIAG; {diagnostic_fields(exc)}", flush=True)
        print("G05-20B2A BLOCKED; NO_ACTIONS; STATE=UNKNOWN")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
