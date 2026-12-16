"""G05-20B2B2B: одноразовий Paper TEST_ONLY; без запуску Gateway."""

import argparse
import ctypes as c
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from threading import Event, Thread

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthMachine, AuthState, Observation
from guardian.guardian_credentials import CredentialStore
from guardian.jab_paper_auth import PaperJAB, collect, preflight, submit_once
from guardian.jab_ready_probe import port_snapshot, target_windows
from guardian.java_access_bridge import discover, login_window, select_target
from guardian.LGE_Guardian import DEFAULT_GATEWAY, DEFAULT_LGE, resolve_profiles
from guardian.native_recovery import (
    EMPTY_PORTS,
    NativeRecoveryAdapter,
    observe_window,
    verify_target,
)
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.windows_backend import WindowsBackend
from guardian.recovery_worker_context import add_worker_context, worker_context
from guardian.worker_ipc import HEADER, MAX_FIELD, PROFILE, read_exact, wipe
from guardian.worker_job import BOOL, DWORD, JobAPI, JobWorker, require

TIMEOUT = 120
MAGIC = b"LGE2"


def make_active_frame(store: CredentialStore) -> bytearray:
    """Кадр без серіалізації сховища; обмежені UTF-8 поля."""
    with store.borrow(PROFILE) as (user, password):
        if not all(0 < len(value) <= MAX_FIELD for value in (user, password)):
            raise ValueError("IPC_FIELD_SIZE")
        frame = bytearray(HEADER.pack(MAGIC, len(user), len(password)))
        try:
            frame.extend(user)
            frame.extend(password)
            return frame
        # noinspection PyBroadException
        except BaseException:
            wipe(frame)
            raise


def receive_active(stream, store: CredentialStore) -> None:
    """Прийняти один повний кадр; не друкувати та не повертати значення."""
    header = bytearray(HEADER.size)
    user, password, extra = bytearray(), bytearray(), bytearray(1)
    try:
        read_exact(stream, header)
        magic, size_user, size_password = HEADER.unpack(header)
        if (
            magic != MAGIC
            or not 0 < size_user <= MAX_FIELD
            or not 0 < size_password <= MAX_FIELD
        ):
            raise ValueError("IPC_HEADER_INVALID")
        user, password = bytearray(size_user), bytearray(size_password)
        read_exact(stream, user)
        read_exact(stream, password)
        if stream.readinto(extra) != 0:
            raise ValueError("IPC_EXTRA_DATA")
        store.put(PROFILE, user, password)
    finally:
        for buffer in (header, user, password, extra):
            wipe(buffer)


def active_command(handle, guard, path, lge_path, fence_path) -> list[str]:
    """Лише службові аргументи; ні логіна, ні пароля."""
    if getattr(sys, "frozen", False):
        raise RuntimeError("FROZEN_TEST_NOT_SUPPORTED")
    if type(handle) is not int or handle <= 0:
        raise ValueError("IPC_HANDLE_INVALID")
    executable = Path(getattr(sys, "_base_executable", None) or sys.executable)
    if not executable.is_absolute() or not executable.is_file():
        raise RuntimeError("INTERPRETER_UNAVAILABLE")
    bootstrap = (
        "import sys; sys.path.insert(0, sys.argv.pop(1)); "
        "from guardian.active_auth_executor import main; "
        "raise SystemExit(main())"
    )
    return [
        str(executable),
        "-I",
        "-c",
        bootstrap,
        str(Path(__file__).resolve().parent.parent),
        "--worker",
        str(handle),
        "--gateway",
        path,
        "--lge",
        lge_path,
        "--fence",
        str(fence_path),
        "--pid",
        str(guard.target.pid),
        "--created",
        str(guard.target.created),
        "--owner",
        str(guard.owner_pid),
        "--owner-created",
        str(guard.owner.created),
    ]


class ActiveJobWorker(JobWorker):
    def start(self, command: list[str], read_handle: int) -> None:
        os.set_handle_inheritable(read_handle, True)
        try:
            self._start(command, inherited_handles=(read_handle,))
        finally:
            os.set_handle_inheritable(read_handle, False)

    def code(self) -> int:
        if not self.process:
            raise RuntimeError("WORKER_UNAVAILABLE")
        status = DWORD()
        require(
            self.api.exit_code(self.process, c.byref(status)), "WORKER_EXIT_CODE_FAILED"
        )
        return status.value


def remaining_ms(deadline: float) -> int:
    remaining = int((deadline - time.monotonic()) * 1000)
    if remaining <= 0:
        raise RuntimeError("AUTH_TIMEOUT")
    return min(remaining, 120000)


class PipeWriter:
    """Потік володіє write fd і кадром; закриття job розриває канал."""

    def __init__(self, fd: int, frame: bytearray):
        self.fd = fd
        self.frame = frame
        self.done = Event()
        self.ok = False
        self.thread = Thread(target=self._write, daemon=True)

    def _write(self) -> None:
        try:
            with memoryview(self.frame) as view:
                offset = 0
                while offset < len(view):
                    count = os.write(self.fd, view[offset:])
                    if not 0 < count <= len(view) - offset:
                        raise OSError("IPC_SHORT_WRITE")
                    offset += count
            self.ok = True
        except OSError:
            self.ok = False
        finally:
            try:
                os.close(self.fd)
            finally:
                wipe(self.frame)
                self.done.set()

    def wait(self, deadline: float):
        if not self.done.wait(remaining_ms(deadline) / 1000) or not self.ok:
            raise RuntimeError("IPC_WRITE_FAILED_OR_TIMEOUT")


def exchange_active(frame, command_factory, deadline: float) -> int:
    """Один job; таймаут запису й очікування використовують один deadline."""
    import msvcrt

    read_fd: int | None = None
    write_fd: int | None = None
    writer = None
    started = False
    try:
        read_fd, write_fd = os.pipe()
        with ActiveJobWorker() as child:
            handle = msvcrt.get_osfhandle(read_fd)
            remaining_ms(deadline)
            child.start(command_factory(handle), handle)
            os.close(read_fd)
            read_fd = None
            writer = PipeWriter(write_fd, frame)
            writer.thread.start()
            started = True
            write_fd = None
            writer.wait(deadline)
            if not child.wait(remaining_ms(deadline)):
                raise RuntimeError("AUTH_WORKER_TIMEOUT")
            return child.code()
    finally:
        if read_fd is not None:
            os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)
        if started and writer is not None:
            # Job уже закрито; успадкований read handle має бути закритий.
            writer.thread.join(5)
            if writer.thread.is_alive():
                raise RuntimeError("IPC_WRITER_EXIT_UNCONFIRMED")
        else:
            wipe(frame)


def fence_directory() -> Path:
    root = os.environ.get("LOCALAPPDATA")
    if not root or not Path(root).is_absolute():
        raise RuntimeError("LOCAL_STATE_PATH_REQUIRED")
    return Path(root) / "LGEGuardian" / "PaperAuthTest"


def require_pending(path: Path):
    """Worker читає лише стан fence; запис належить власнику lock."""
    expected = (fence_directory() / "auth_fence.sqlite3").resolve()
    if path.resolve() != expected or not expected.is_file():
        raise RuntimeError("FENCE_UNAVAILABLE")
    with closing(
        sqlite3.connect(expected.as_uri() + "?mode=ro", uri=True, timeout=1.0)
    ) as db:
        if db.execute("PRAGMA user_version").fetchone() != (1,) or db.execute(
            "SELECT id,pending FROM fence"
        ).fetchall() != [(1, 1)]:
            raise RuntimeError("FENCE_PENDING_REQUIRED")


def check_isolation(backend, guard, path, lge_backend):
    target = verify_target(backend, guard, path)
    if lge_backend.snapshot():
        raise RuntimeError("LGE_PROCESS_PRESENT")
    return target


def worker(args) -> int:
    """Реальний submit тільки після перевірки job, owner, fence та Paper."""
    import msvcrt

    if args.owner != os.getppid() or args.worker <= 0:
        raise RuntimeError("OWNER_CHANGED")
    os.set_handle_inheritable(args.worker, False)
    fd = msvcrt.open_osfhandle(args.worker, os.O_RDONLY | os.O_BINARY)
    with os.fdopen(fd, "rb", buffering=0) as stream, CredentialStore() as store:
        run_action(args, stream, store)
    return 0


def run_action(args, stream, store):
    api = WindowsIdentityAPI()
    backend = WindowsBackend([args.gateway])
    lge = WindowsBackend([args.lge, DEFAULT_LGE])
    guard = IdentityGuard(api, PROFILE, args.gateway, args.pid, owner_pid=args.owner)
    own = api.read(os.getpid())
    if (
        own.sid != guard.owner.sid
        or own.session_id != guard.owner.session_id
        or guard.owner.created != args.owner_created
        or guard.target.created != args.created
    ):
        raise RuntimeError("IDENTITY_CHANGED")
    job = JobAPI()
    member = BOOL()
    require(job.in_job(-1, None, c.byref(member)), "JOB_QUERY_FAILED")
    if not member.value:
        raise RuntimeError("JOB_MEMBERSHIP_REQUIRED")
    coexist = worker_context(args, guard, backend, api)

    def check_context():
        if coexist is not None:
            coexist()
            return verify_target(backend, guard, args.gateway)
        return check_isolation(backend, guard, args.gateway, lge)

    target = check_context()
    hwnd = login_window(target.pid)
    fence_path = Path(args.fence)

    def identity():
        check_context()
        require_pending(fence_path)

    def verify():
        identity()
        if (
            target_windows(target.pid) != (hwnd,)
            or login_window(target.pid) != hwnd
            or port_snapshot(backend, target.pid) != EMPTY_PORTS
        ):
            raise RuntimeError("LOGIN_CONTEXT_CHANGED")

    verify()
    dll = Path(args.gateway).parent / "jre" / "bin" / "windowsaccessbridge-64.dll"
    bridge = PaperJAB(dll)
    vm, root = bridge.root(hwnd)

    def action(_metadata, refs):
        preflight(bridge, vm, refs, verify)
        receive_active(stream, store)
        verify()
        submit_once(bridge, vm, refs, verify, store)

    discover(bridge, vm, root, on_controls=action)
    store.clear(PROFILE)
    # Не вважаємо появу порту підтвердженням READY. Той самий job
    # чекає пасивного статусу; батьківський deadline обмежує всі виклики.
    while True:
        identity()
        ports = port_snapshot(backend, target.pid)
        if ports[0] != "NOT_LISTENING" or ports[1] == "LISTENER_CONFLICT":
            raise RuntimeError("PORT_CONFLICT")
        try:
            windows = target_windows(target.pid)
        except RuntimeError:
            windows = ()
        if len(windows) == 1 and ports[1] == "LISTENING_OWNED":

            def status_verify():
                identity()
                if target_windows(target.pid) != windows:
                    raise RuntimeError("TARGET_CHANGED")

            observed = observe_window(
                backend, guard, args.gateway, windows[0], bridge, status_verify
            )
            if observed == Observation.CONNECTED:
                status_verify()
                return
            if observed == Observation.CONFLICT:
                raise RuntimeError("PORT_CONFLICT")
        time.sleep(0.5)


def authorized_once(
    fence, machine, store, verify, exchange, confirm_ready, *, now=time.monotonic
):
    """Порядок дій: перевірка, дозвіл, durable PENDING, один виклик."""
    if fence.pending():
        raise RuntimeError("FENCE_OPERATOR_REQUIRED")
    verify()
    started = now()
    decision = machine.step(
        Observation.LOGIN,
        now=started,
        run=True,
        credentials_present=store.has_credentials(PROFILE),
        authorize_submission=True,
    )
    if not decision.submit_once:
        raise RuntimeError("SUBMISSION_NOT_ALLOWED")
    deadline = started + TIMEOUT
    fence.arm()
    verify()
    result = exchange(deadline)
    verify()
    machine.report_submission(reported=result == 0, now=now())
    if result != 0:
        raise RuntimeError("AUTH_OUTCOME_UNKNOWN")
    if not confirm_ready():
        raise RuntimeError("READY_NOT_CONFIRMED")
    ready = machine.step(Observation.CONNECTED, now=now(), run=True)
    if ready.state != AuthState.READY:
        raise RuntimeError("READY_NOT_CONFIRMED")
    fence.resolve_ready()


def parent(args) -> int:
    fence = AuthFence(fence_directory())
    if args.provision_fence:
        fence.provision()
        print("G05-20B2B2B FENCE_PROVISIONED; NO_ACTIONS")
        return 0
    profiles, _ = resolve_profiles(args.config, {PROFILE: args.gateway})
    path = profiles[PROFILE] or DEFAULT_GATEWAY
    lge_path = profiles["LGE"] or DEFAULT_LGE
    backend = WindowsBackend([path])
    lge = WindowsBackend([lge_path, DEFAULT_LGE])
    with fence, CredentialStore() as store:
        if fence.pending():
            raise RuntimeError("FENCE_OPERATOR_REQUIRED")
        adapter = NativeRecoveryAdapter(backend, path, fence)
        target = select_target(backend, path)
        guard = adapter.bind(target.pid)

        def verify():
            check_isolation(backend, guard, path, lge)

        verify()
        if adapter.observe(guard) != Observation.LOGIN:
            raise RuntimeError("PAPER_LOGIN_NOT_CONFIRMED")
        verify()
        print("G05-20B2B2B PAPER_PREFLIGHT_OK; FENCE_PENDING=False", flush=True)
        if not args.confirm_isolated_empty_paper:
            print("CHECK_ONLY; launch_actions=0 login_actions=0 broker_requests=0")
            return 0
        if not sys.stdin.isatty():
            raise RuntimeError("CONSOLE_REQUIRED")
        collect(store)
        # Перевірка після введення credentials оператором.
        verify()
        if adapter.observe(guard) != Observation.LOGIN:
            raise RuntimeError("PAPER_LOGIN_NOT_CONFIRMED")

        def exchange(deadline):
            print("FENCE_PENDING_COMMITTED; WORKER_START", flush=True)
            frame = make_active_frame(store)
            return exchange_active(
                frame,
                lambda handle: active_command(
                    handle, guard, path, lge_path, fence.path
                ),
                deadline,
            )

        def confirm_ready():
            verify()
            return port_snapshot(backend, target.pid) == (
                "NOT_LISTENING",
                "LISTENING_OWNED",
            )

        authorized_once(
            fence,
            AuthMachine(auth_timeout=TIMEOUT),
            store,
            verify,
            exchange,
            confirm_ready,
        )
        print("G05-20B2B2B PASS; STATE=READY; FENCE_PENDING=False")
        print("PASSIVE_ONLY; NO_AUTO_RETRY; NO_API_HANDSHAKE")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="G05-20B2B2B Paper TEST_ONLY")
    parser.add_argument("--config")
    parser.add_argument("--gateway")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--provision-fence", action="store_true")
    modes.add_argument("--confirm-isolated-empty-paper", action="store_true")
    modes.add_argument("--worker", type=int, help=argparse.SUPPRESS)
    for name in ("pid", "created", "owner", "owner-created"):
        parser.add_argument(f"--{name}", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--lge", help=argparse.SUPPRESS)
    parser.add_argument("--fence", help=argparse.SUPPRESS)
    if os.name != "nt":
        return 2
    add_worker_context(parser)
    args = parser.parse_args()
    try:
        if args.worker is not None:
            return worker(args)
        if args.test_coexistence is not None:
            return 2
        return parent(args)
    # noinspection PyBroadException
    except (Exception, KeyboardInterrupt) as exc:
        # Ніколи не виводити довільний текст винятку або секрети.
        if args.worker is None:
            print("G05-20B2B2B BLOCKED_OR_UNKNOWN; CHECK_UI; NO_AUTO_RETRY")
            if isinstance(exc, RuntimeError) and str(exc) in {
                "FENCE_OPERATOR_REQUIRED",
                "PAPER_LOGIN_NOT_CONFIRMED",
                "AUTH_TIMEOUT",
                "AUTH_WORKER_TIMEOUT",
                "AUTH_OUTCOME_UNKNOWN",
                "IPC_WRITE_FAILED_OR_TIMEOUT",
                "IPC_WRITER_EXIT_UNCONFIRMED",
                "READY_NOT_CONFIRMED",
                "LGE_PROCESS_PRESENT",
                "CONSOLE_REQUIRED",
                "FENCE_UNAVAILABLE",
                "TARGET_CHANGED",
                "JAB_WORKER_TIMEOUT",
                "JAB_WORKER_FAILED",
            }:
                print(str(exc))
            print("IF_PENDING: OPERATOR_REQUIRED; DO_NOT_DELETE_FENCE")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
