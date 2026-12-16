"""G05-20B2A: нативний адаптер спостереження; авторизацію не активовано."""

import argparse
import os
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
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.recovery_cycle import PROFILE, RecoveryCycle
from guardian.windows_backend import WindowsBackend
from guardian.recovery_worker_context import add_worker_context, worker_context

EMPTY_PORTS = ("NOT_LISTENING", "NOT_LISTENING")
WORKER_TIMEOUT = 60


def run_worker(command, *, timeout=WORKER_TIMEOUT) -> Observation:
    """Ізольований READ_ONLY worker; stdout містить лише фіксований статус."""
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired:
        raise RuntimeError("JAB_WORKER_TIMEOUT") from None
    if result.returncode != 0:
        raise RuntimeError("JAB_WORKER_FAILED")
    for observation in Observation:
        if result.stdout.strip() == observation.value.encode("ascii"):
            return observation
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
    except (Exception, KeyboardInterrupt):
        # Межа процесу: не виводити довільний текст помилки або UI.
        print("G05-20B2A BLOCKED; NO_ACTIONS; STATE=UNKNOWN")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
