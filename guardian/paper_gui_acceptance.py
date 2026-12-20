"""G07-05B-05A TEST_ONLY: явне нативне приймання GUI, лише Paper.

Штатний --gui не змінюється. Один вибраний брокер на сеанс GUI.
AuthFence відкриває worker RecoveryPump; не створюємо і не скидаємо його.
"""

import argparse
import ctypes
import ntpath
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from ctypes import wintypes
from functools import partial
from pathlib import Path
from time import monotonic

from guardian import active_auth_executor as gateway_auth
from guardian import tws_active_recovery as tws_auth
from guardian.auth_fence import AuthFence
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian
from guardian.guardian_credentials import CredentialStore
from guardian.gui_recovery import RecoveryFactory, RecoverySession
from guardian.java_access_bridge import login_window
from guardian.LGE_Guardian import default_config_path, observe, resolve_profiles
from guardian.native_recovery import run_worker
from guardian.process_identity import WindowsIdentityAPI
from guardian.process_monitor import current_session_id
from guardian.recovery_cycle import CycleResult, RecoveryCycle
from guardian.recovery_native_session import (
    AUTH_TIMEOUT,
    GATEWAY,
    NAMES,
    TWS,
    build_native_pair,
)
from guardian.recovery_permission import RecoveryPermission
from guardian.single_instance import InstanceLock
from guardian.tws_auth_diagnostics import error_reason, result_fields
from guardian.tws_recovery_session import is_login_window
from guardian.windows_backend import WindowsAPI, WindowsBackend
from guardian.worker_ipc import wipe


def fence_directory(profile: str) -> Path:
    if profile == GATEWAY:
        return gateway_auth.fence_directory()
    if profile == TWS:
        return tws_auth.fence_path().parent
    raise ValueError("BROKER_PROFILE_REQUIRED")


def checked_paths(profile: str, paths: dict[str, str | None]) -> dict[str, str]:
    if profile not in (GATEWAY, TWS) or set(paths) != set(NAMES):
        raise ValueError("ALL_PATHS_REQUIRED")
    result = {}
    for name, path in paths.items():
        if not path or ntpath.basename(path).casefold() != NAMES[name]:
            raise ValueError("PROFILE_PATH_MISMATCH")
        result[name] = path
    exe = Path(result[profile])
    if not exe.is_file():
        raise RuntimeError("BROKER_EXE_UNAVAILABLE")
    if not (exe.parent / "jre/bin/windowsaccessbridge-64.dll").is_file():
        raise RuntimeError("JAB_DLL_UNAVAILABLE")
    return result


def gateway_login_ready(pid: int) -> bool:
    # Лише HWND/title. Повну Paper-форму перевіряє ізольований JAB worker.
    try:
        return bool(login_window(pid))
    except RuntimeError as exc:
        if str(exc) == "LOGIN_WINDOW_ABSENT_OR_AMBIGUOUS":
            return False
        raise


def check_fence(fence: AuthFence) -> None:
    if not fence.path.is_file():
        raise RuntimeError("FENCE_UNAVAILABLE")


def preflight(profile: str, paths: dict[str, str | None]) -> None:
    checked_paths(profile, paths)
    fence = AuthFence(fence_directory(profile))
    check_fence(fence)
    with fence:
        if fence.pending():
            raise RuntimeError("INHERITED_PENDING_OPERATOR_REQUIRED")
    print(
        f"PREFLIGHT_PASS; PROFILE={profile}; FENCE_PENDING=False; NO_SUBMIT", flush=True
    )


@contextmanager
def native_session(
    profile: str,
    paths: dict[str, str | None],
    store: CredentialStore,
    permission: RecoveryPermission,
    lease: object,
    *,
    quiet_tws: bool = False,
) -> Iterator[Callable[[], CycleResult]]:
    """Викликається тільки в робочому потоці, без persistent RUN intent."""
    if quiet_tws and profile != TWS:
        raise ValueError("QUIET_TWS_PROFILE_REQUIRED")
    resolved = checked_paths(profile, paths)
    fence = AuthFence(fence_directory(profile))
    check_fence(fence)
    with fence, tempfile.TemporaryDirectory(prefix="lge-paper-") as tmp:
        if fence.pending():
            raise RuntimeError("INHERITED_PENDING_OPERATOR_REQUIRED")
        launches = dispatches = submits = 0

        def launch(args, *, cwd, shell):
            nonlocal launches
            child = subprocess.Popen(args, cwd=cwd, shell=shell)
            launches += 1
            print(
                f"LAUNCH; PROFILE={profile}; PID={child.pid}; COUNT={launches}",
                flush=True,
            )
            return child

        def exchange(frame, command, deadline):
            nonlocal dispatches
            dispatches += 1
            # До передачі frame делегату очищення залишається нашим.
            try:
                print(
                    f"AUTH_WORKER_DISPATCH; PROFILE={profile}; " f"COUNT={dispatches}",
                    flush=True,
                )
            except BaseException:
                wipe(frame)
                raise
            if profile != TWS:
                return gateway_auth.exchange_active(frame, command, deadline)
            try:
                result = gateway_auth.exchange_active(frame, command, deadline)
            # noinspection PyBroadException
            except (Exception, KeyboardInterrupt) as exc:
                print(
                    f"TWS_AUTH_EXCHANGE_DIAG; PROFILE=TWS; CODE={error_reason(exc)}",
                    flush=True,
                )
                raise
            print(
                f"TWS_AUTH_WORKER_RESULT; PROFILE=TWS; {result_fields(result)}",
                flush=True,
            )
            return result

        backend, adapter = build_native_pair(
            profile,
            resolved,
            fence,
            store,
            permission,
            lease,
            api=WindowsAPI(),
            identity_api=WindowsIdentityAPI(),
            session_provider=current_session_id,
            launcher=launch,
            exchange=exchange,
            runner=run_worker,
            login_ready=gateway_login_ready if profile == GATEWAY else is_login_window,
            clock=monotonic,
            test_coexistence=True,
        )
        profiles = {
            profile: Profile(
                profile,
                resolved[profile],
                enabled=True,
                auto_start=True,
                auto_recover=True,
                initial_intent=Intent.RUN,
                missing_grace=3,
                startup_grace=90,
                max_attempts=3,
            )
        }
        # Не читаємо/пишемо штатний intent.json. RUN діє тільки в цьому GUI.
        core = Guardian(
            profiles,
            IntentStore(Path(tmp) / "intent.json", profiles),
            backend,
            backend.session_id,
            lambda *_a, **_kw: None,
            monotonic,
        )
        from guardian.ready_lge_startup import ReadyLgeStartup

        lge_startup = (
            ReadyLgeStartup(adapter, quiet_tws=quiet_tws)
            if profile == GATEWAY or quiet_tws
            else None
        )
        cycle = RecoveryCycle(
            core,
            adapter,
            store,
            fence=fence,
            profile=profile,
            auth_timeout=AUTH_TIMEOUT,
            test_ready_exit=partial(adapter.confirm_ready_exit, quiet_tws=quiet_tws),
            test_ready_lge=lge_startup,
            test_ready_tws=adapter.observe_quiet_tws if quiet_tws else None,
        )
        previous = None

        def tick() -> CycleResult:
            nonlocal previous, submits
            result = cycle.tick(authorize_submission=True)
            submits += int(result.submitted)
            pending = fence.pending()
            guard = cycle.guard
            pid = guard.target.pid if guard is not None else 0
            process = result.process.value if result.process else "-"
            state = process, result.auth.value, pending, pid, launches, submits
            if state != previous:
                print(
                    f"RECOVERY; PROFILE={profile}; PID={pid}; PROCESS={process}; "
                    f"STATE={result.auth.value}; FENCE_PENDING={pending}; "
                    f"LAUNCHES={launches}; SUBMITS_REPORTED={submits}",
                    flush=True,
                )
                previous = state
            return result

        print(f"RUN_SESSION_OPEN; PROFILE={profile}; FENCE_PENDING=False", flush=True)
        if quiet_tws:
            print(
                "TWS_QUIET_MONITOR; PAPER_UI_LAST_READY=UI_ONLY; "
                "BROKER_READY_NOT_RECHECKED",
                flush=True,
            )
        try:
            yield tick
        finally:
            # Не змінюємо fence: навіть при STOP невизначений результат
            # залишиться PENDING. Не закриваємо брокерські процеси.
            print(
                f"RUN_SESSION_DRAINED; PROFILE={profile}; "
                f"FENCE_PENDING={fence.pending()}; LAUNCHES={launches}; "
                f"AUTH_DISPATCHES={dispatches}; SUBMITS_REPORTED={submits}",
                flush=True,
            )


def make_factory(selected: str, *, quiet_tws: bool = False) -> RecoveryFactory:
    if quiet_tws and selected != TWS:
        raise ValueError("QUIET_TWS_PROFILE_REQUIRED")

    def factory(profile, paths, store, permission, lease) -> RecoverySession:
        if profile != selected:
            raise ValueError("PAPER_TEST_PROFILE_MISMATCH")
        # noinspection PyTypeChecker
        return native_session(
            profile, paths, store, permission, lease, quiet_tws=quiet_tws
        )

    return factory


@contextmanager
def broker_slot(name=r"Global\LGE_Guardian_Paper_Broker"):
    """Один RUN на машину. Windows закриває handle і при аварії Guardian."""
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexW
    create.argtypes = [wintypes.LPVOID, wintypes.BOOL, wintypes.LPCWSTR]
    create.restype = wintypes.HANDLE
    close = kernel.CloseHandle
    close.argtypes = [wintypes.HANDLE]
    close.restype = wintypes.BOOL
    # Взаємне виключення за існуванням об'єкта, без очікування на власника.
    ctypes.set_last_error(0)
    handle = create(None, False, name)
    error = ctypes.get_last_error()
    try:
        if not handle or error:
            print("BROKER_RUN_BLOCKED; WINERROR=" + str(error), flush=True)
            raise RuntimeError("BROKER_SLOT_UNAVAILABLE")
        yield
    finally:
        if handle:
            close(handle)


def exclusive_factory(factory: RecoveryFactory) -> RecoveryFactory:
    """Спільний допуск Gateway та TWS до початку і до завершення сеансу."""

    def guarded(
        profile: str,
        paths: dict[str, str | None],
        store: CredentialStore,
        permission: RecoveryPermission,
        lease: object,
    ) -> RecoverySession:
        @contextmanager
        def session() -> Iterator[Callable[[], CycleResult]]:
            with broker_slot():
                with factory(profile, paths, store, permission, lease) as tick:
                    yield tick

        return session()

    return guarded


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="G07-05B-05A Paper GUI TEST_ONLY")
    parser.add_argument("--profile", required=True, choices=(GATEWAY, TWS))
    parser.add_argument("--confirm-paper", action="store_true", required=True)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--quiet-tws", action="store_true")
    args = parser.parse_args(argv)
    if args.quiet_tws and args.profile != TWS:
        parser.error("--quiet-tws requires --profile TWS")
    try:
        if os.name != "nt" or getattr(sys, "frozen", False):
            raise RuntimeError("WINDOWS_PYTHON_REQUIRED")
        if current_session_id() <= 0:
            raise RuntimeError("INTERACTIVE_SESSION_REQUIRED")
        paths, source = resolve_profiles(args.config, {})
        # Один екземпляр нативного приймання незалежно від профілю.
        lock = gateway_auth.fence_directory().parent / "paper_gui_acceptance.lock"
        with InstanceLock(lock):
            preflight(args.profile, paths)
            from guardian.guardian_gui import run_gui

            print(
                "G07-05B-05A NATIVE_PAPER_TEST_ONLY; INTENT=STOP; "
                "NO_BROKER_API; LGE_RECOVERY_DISABLED",
                flush=True,
            )
            return run_gui(
                paths,
                source,
                4002,
                WindowsBackend,
                observe,
                args.config or default_config_path(),
                test_recovery_factory=exclusive_factory(
                    make_factory(args.profile, quiet_tws=args.quiet_tws),
                ),
                native_test_profile=args.profile,
            )
    except (ImportError, OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        # Лише фіксовані діагностичні коди, без довільного тексту винятків.
        code = (
            str(exc)
            if isinstance(exc, RuntimeError)
            and str(exc)
            in {
                "WINDOWS_PYTHON_REQUIRED",
                "INTERACTIVE_SESSION_REQUIRED",
                "BROKER_EXE_UNAVAILABLE",
                "JAB_DLL_UNAVAILABLE",
                "FENCE_UNAVAILABLE",
                "INHERITED_PENDING_OPERATOR_REQUIRED",
                "LOCAL_STATE_PATH_REQUIRED",
            }
            else type(exc).__name__
        )
        print(
            f"G07-05B-05A BLOCKED; CODE={code}; CHECK_UI; DO_NOT_DELETE_FENCE",
            flush=True,
        )
        return 2


if __name__ == "__main__":
    sys.exit(main())
