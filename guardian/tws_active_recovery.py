"""G06-31E3B: TWS Paper, один активний worker на транзакцію RecoveryCycle.

Батько володіє AuthFence, worker лише читає PENDING. За замовчуванням
штатна точка входу Guardian не використовує цей адаптер.
"""

import argparse
import ctypes as c
import math
import os
import sqlite3
import sys
import time
from contextlib import ExitStack, closing, contextmanager
from pathlib import Path

from guardian.active_auth_executor import exchange_active
from guardian.LGE_Guardian import DEFAULT_GATEWAY, DEFAULT_LGE
from guardian.guardian_credentials import CredentialStore
from guardian.jab_paper_auth import PaperJAB
from guardian.jab_protected_input import MAX_FIELD, transfer_field
from guardian.jab_ready_probe import target_windows
from guardian.java_access_bridge import STATES, _decode
from guardian.native_recovery import verify_target
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.tws_form import Control, FORM_CANDIDATE, check_form
from guardian.tws_auth_diagnostics import Stage, WorkerDiagnostic
from guardian.tws_native_recovery import (
    BUTTON_ROLES, PROFILE, REQUIRED, NativeTwsRecoveryAdapter,
)
from guardian.tws_protected_submit import ProtectedSubmit
from guardian.tws_ready_probe import authenticated, meta, scan
from guardian.windows_backend import WindowsBackend
from guardian.recovery_worker_context import add_worker_context, worker_context
from guardian.worker_ipc import HEADER, read_exact, wipe
from guardian.worker_job import BOOL, JobAPI, require

MAGIC = b"LGET"
TIMEOUT = 60
# TEST_ONLY: попередній бюджет активної фази + окремий бюджет читання UI.
TEST_WORKER_TIMEOUT = TIMEOUT + TIMEOUT
TEST_SUBMIT_DEADLINE_FLAG = '--test-submit-deadline'
FIELDS = {"Username": "text", "Password": "password text"}


def fence_path():
    root = os.environ.get("LOCALAPPDATA")
    if not root or not Path(root).is_absolute():
        raise RuntimeError("LOCAL_STATE_PATH_REQUIRED")
    return (Path(root) / "LGEGuardian/TWSRecovery/auth_fence.sqlite3").resolve()


def valid(value):
    return 0 < len(value) <= MAX_FIELD and all(32 <= n <= 126 for n in value)


def make_frame(store):
    with store.borrow(PROFILE) as (user, password):
        if not valid(user) or not valid(password):
            raise RuntimeError("INPUT_NOT_SUPPORTED")
        frame = bytearray(HEADER.pack(MAGIC, len(user), len(password)))
        try:
            frame.extend(user)
            frame.extend(password)
            return frame
        except BaseException:
            wipe(frame)
            raise


def receive_frame(stream, store):
    header = bytearray(HEADER.size)
    user, password, extra = bytearray(), bytearray(), bytearray(1)
    try:
        read_exact(stream, header)
        magic, ulen, plen = HEADER.unpack(header)
        if magic != MAGIC or not (0 < ulen <= MAX_FIELD and 0 < plen <= MAX_FIELD):
            raise RuntimeError("IPC_HEADER_INVALID")
        user, password = bytearray(ulen), bytearray(plen)
        read_exact(stream, user)
        read_exact(stream, password)
        if stream.readinto(extra) != 0 or not valid(user) or not valid(password):
            raise RuntimeError("IPC_PAYLOAD_INVALID")
        store.put(PROFILE, user, password)
    finally:
        for buffer in (header, user, password, extra):
            wipe(buffer)


class PendingReader:
    """Worker не може змінювати fence і не відкриває lock власника."""

    def __init__(self):
        self._received = False
        self._claimed = False

    def accept_dispatch(self):
        """Лише після перевірки parent/job та отримання повного IPC-кадру."""
        if self._received or self._claimed or not self.pending():
            raise RuntimeError("WORKER_DISPATCH_BLOCKED")
        self._received = True

    def claim_submission(self):
        if not self._received or self._claimed or not self.pending():
            raise RuntimeError("WORKER_DISPATCH_BLOCKED")
        self._claimed = True

    @staticmethod
    def pending():
        path = fence_path()
        if not path.is_file():
            raise RuntimeError("FENCE_UNAVAILABLE")
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True,
                                     timeout=1.0)) as db:
            if db.execute("PRAGMA user_version").fetchone() != (1,):
                raise RuntimeError("FENCE_SCHEMA_INVALID")
            rows = db.execute("SELECT id,pending FROM fence").fetchall()
            if rows != [(1, 1)]:
                raise RuntimeError("FENCE_PENDING_REQUIRED")
        return True


def worker_command(handle, guard, path, gateway, lge):
    if getattr(sys, "frozen", False):
        raise RuntimeError("FROZEN_WORKER_NOT_SUPPORTED")
    if type(handle) is not int or handle <= 0:
        raise RuntimeError("IPC_HANDLE_INVALID")
    exe = Path(getattr(sys, "_base_executable", None) or sys.executable)
    if not exe.is_absolute() or not exe.is_file():
        raise RuntimeError("INTERPRETER_UNAVAILABLE")
    bootstrap = (
        "import sys; sys.path.insert(0, sys.argv.pop(1)); "
        "from guardian.tws_active_recovery import main; raise SystemExit(main())"
    )
    return [
        str(exe), "-I", "-c", bootstrap, str(Path(__file__).resolve().parent.parent),
        "--worker", str(handle), "--tws", path, "--gateway", gateway, "--lge", lge,
        "--pid", str(guard.target.pid), "--created", str(guard.target.created),
        "--owner", str(guard.owner_pid), "--owner-created", str(guard.owner.created),
    ]


class ActiveTwsRecoveryAdapter(NativeTwsRecoveryAdapter):
    """Явно активований адаптер; тільки процес, запущений цим Guardian."""

    def __init__(self, backend, path, fence, *, gateway, lge, api=None,
                 exchange=exchange_active, allow_submit=False):
        super().__init__(backend, path, fence, api=api)
        if type(allow_submit) is not bool:
            raise ValueError("INVALID_SUBMISSION_PERMISSION")
        if fence.path.resolve() != fence_path():
            raise RuntimeError("TWS_FENCE_PATH_MISMATCH")
        self.gateway, self.lge = gateway, lge
        self.exchange = exchange
        self.allow_submit = allow_submit

    def submit(self, guard, store):
        if type(self.allow_submit) is not bool or not self.allow_submit:
            raise RuntimeError("NATIVE_SUBMISSION_NOT_ENABLED")
        if self.fence.path.resolve() != fence_path():
            raise RuntimeError("TWS_FENCE_PATH_MISMATCH")
        if guard.profile != PROFILE or guard.owner_pid != os.getpid():
            raise RuntimeError("OWNER_OR_PROFILE_CHANGED")
        verify_target(self.backend, guard, self.path)
        if not self.launched_here(guard) or not self.fence.pending():
            raise RuntimeError("SUBMISSION_NOT_OWNED")
        # Не можна повторно dispatch навіть через інший адаптер того самого fence.
        self.fence.claim_submission()
        frame = make_frame(store)
        try:
            verify_target(self.backend, guard, self.path)
            if not self.launched_here(guard) or not self.fence.pending():
                raise RuntimeError("SUBMISSION_NOT_OWNED")
            result = self.exchange(
                frame,
                lambda handle: worker_command(
                    handle, guard, self.path, self.gateway, self.lge,
                ),
                time.monotonic() + TIMEOUT,
            )
            verify_target(self.backend, guard, self.path)
            return type(result) is int and result == 0 and self.fence.pending()
        finally:
            wipe(frame)


@contextmanager
def login_scan(api, hwnd):
    """Знімок лише метаданих; retained refs звільняються на всіх шляхах."""
    controls, fields, refs, buttons = [], [], {}, []
    count = 0
    vm, root = api.root(hwnd)

    def visit(ref, route):
        nonlocal count
        keep = False
        try:
            count += 1
            if count > 4096 or len(route) > 40:
                raise RuntimeError("TREE_LIMIT")
            info = api.info(vm, ref)
            role, states = meta(info)
            if role in BUTTON_ROLES:
                name = _decode(info.name)
                controls.append(Control(name, role, frozenset(STATES & states),
                                        bool(info.accessibleAction)))
                if name == "Paper Log In" and role == "push button":
                    buttons.append((route, api.actions(vm, ref), ref))
                    keep = True
            if "editable" in states and "showing" in states:
                ok = REQUIRED <= states
                fields.append((role, ok))
                if ok and role in FIELDS.values():
                    if role in refs:
                        raise RuntimeError("DUPLICATE_FIELD")
                    refs[role] = ref
                    keep = True
            if not 0 <= info.childrenCount <= 4096:
                raise RuntimeError("CHILD_COUNT_INVALID")
            for index in range(info.childrenCount):
                child = api.child(vm, ref, index)
                if not child:
                    raise RuntimeError("CHILD_UNAVAILABLE")
                visit(child, (*route, index))
        finally:
            if not keep:
                api.release(vm, ref)

    try:
        visit(root, ())
        if (len(buttons) != 1 or set(refs) != set(FIELDS.values())
                or check_form(tuple(controls), tuple(fields)) != FORM_CANDIDATE):
            raise RuntimeError("FORM_OR_MODE_BLOCKED")
        button_route, button_actions, button = buttons[0]
        if button_actions != ("click",):
            raise RuntimeError("LOGIN_ACTION_INVALID")
        snapshot = tuple(controls), tuple(fields), button_route, button_actions
        yield vm, refs, button, snapshot
    finally:
        for retained_ref in refs.values():
            api.release(vm, retained_ref)
        for _, _, retained_ref in buttons:
            api.release(vm, retained_ref)


def require_submit_time(deadline):
    if deadline is not None and time.monotonic() >= deadline:
        raise RuntimeError("AUTH_TIMEOUT")


def checked_submit_deadline(args):
    deadline = getattr(args, 'test_submit_deadline', None)
    if deadline is not None:
        if (getattr(args, 'test_coexistence', None) is None
                or type(deadline) not in (int, float) or not math.isfinite(deadline)
                or deadline > time.monotonic() + TIMEOUT):
            raise RuntimeError("AUTH_TIMEOUT")
        require_submit_time(deadline)
    return deadline


def submit_form(api, hwnd, verify, fence, store, *, diagnostic=None,
                submit_deadline=None):
    """Одна спроба; очищення тільки до фактичного натискання."""
    if diagnostic is not None:
        diagnostic.mark(Stage.FORM_PREPARE)
    require_submit_time(submit_deadline)
    model = ProtectedSubmit(fence)
    if not model.begin_prearmed(True):
        raise RuntimeError("FENCE_PENDING_REQUIRED")
    attempted, snapshots = [], []
    clicked = False

    def enabled():
        verify()
        with login_scan(api, hwnd) as (vm, _, button, _snapshot):
            result = "enabled" in meta(api.info(vm, button))[1]
            verify()
            return result

    def wait_enabled(expected):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            if enabled() == expected:
                return
            time.sleep(0.05)
        raise RuntimeError("LOGIN_BUTTON_STATE_TIMEOUT")

    def write(field, *, clear=False):
        verify()
        with login_scan(api, hwnd) as (vm, refs, _, _snapshot):
            ref = refs[FIELDS[field]]
            role, states = meta(api.info(vm, ref))
            if role != FIELDS[field] or not REQUIRED <= states:
                raise RuntimeError("FIELD_CHANGED")
            if not clear:
                require_submit_time(submit_deadline)
                attempted.append(field)

            def set_field(vm_id, field_ref, buffer):
                if not clear:
                    require_submit_time(submit_deadline)
                # noinspection PyProtectedMember
                return api._set_text(vm_id, field_ref, buffer)

            api.pump()
            # Перевіряємо час безпосередньо перед setter, cleanup не блокуємо.
            if not transfer_field(store, fence, verify, set_field, vm, ref,
                                  field, profile=PROFILE, clear=clear):
                raise RuntimeError("FIELD_WRITE_FAILED")
            verify()

    def observe():
        with login_scan(api, hwnd) as (_, _, _, current):
            snapshots.append(current)
            return current

    def click(route):
        nonlocal clicked
        with login_scan(api, hwnd) as (vm, _, ref, current):
            if current != snapshots[-1] or current[2] != route:
                raise RuntimeError("LOGIN_BUTTON_CHANGED")
            info = api.info(vm, ref)
            role, states = meta(info)
            if (role != "push button" or not info.accessibleAction
                    or _decode(info.name) != "Paper Log In"
                    or not {"enabled", "showing", "visible"} <= states
                    or api.actions(vm, ref) != ("click",)):
                raise RuntimeError("LOGIN_BUTTON_CHANGED")
            verify()
            if clicked or not fence.pending():
                raise RuntimeError("SUBMIT_BLOCKED")
            require_submit_time(submit_deadline)
            clicked = True
            if diagnostic is not None:
                diagnostic.mark(Stage.CLICK_ATTEMPTED)
            return bool(api.click(vm, ref))

    if enabled():
        raise RuntimeError("LOGIN_BUTTON_ALREADY_ENABLED")
    try:
        if diagnostic is not None:
            diagnostic.mark(Stage.FORM_INPUT)
        for field_name in FIELDS:
            write(field_name)
        wait_enabled(True)
        if not model.confirm_input(True):
            raise RuntimeError("INPUT_CONFIRMATION_BLOCKED")
        store.clear(PROFILE)
        if diagnostic is not None:
            diagnostic.mark(Stage.FORM_SUBMIT)
        if not model.submit(verify, observe, click):
            raise RuntimeError("PROTECTED_SUBMIT_BLOCKED")
    finally:
        try:
            if not clicked:
                failed = False
                for field_name in reversed(attempted):
                    # Cleanup має спробувати очистити всі поля навіть при відмові.
                    # noinspection PyBroadException
                    try:
                        write(field_name, clear=True)
                    except Exception:
                        failed = True
                if failed:
                    raise RuntimeError("MANUAL_CLEAR_REQUIRED")
                if attempted:
                    wait_enabled(False)
        finally:
            store.clear(PROFILE)


def worker(args, *, diagnostic=None):
    import msvcrt

    if args.owner != os.getppid() or args.worker <= 0:
        raise RuntimeError("OWNER_CHANGED")
    submit_deadline = checked_submit_deadline(args)
    api = WindowsIdentityAPI()
    paths = [args.tws, args.gateway, args.lge, DEFAULT_GATEWAY, DEFAULT_LGE]
    if getattr(args, 'test_coexistence', None) is not None:
        # Повний inventory перевіряє coexist; локальний backend лише для JAB.
        paths = [args.tws]
    backend = WindowsBackend(paths)
    guard = IdentityGuard(api, PROFILE, args.tws, args.pid, owner_pid=args.owner)
    own = api.read(os.getpid())
    if (own.sid != guard.owner.sid or own.session_id != guard.owner.session_id
            or guard.owner.created != args.owner_created
            or guard.target.created != args.created):
        raise RuntimeError("IDENTITY_CHANGED")
    member = BOOL()
    require(JobAPI().in_job(-1, None, c.byref(member)), "JOB_QUERY_FAILED")
    require(member.value, "JOB_MEMBERSHIP_REQUIRED")
    fence = PendingReader()
    coexist = worker_context(args, guard, backend, api)

    def identity():
        if coexist is not None:
            coexist()
        verify_target(backend, guard, args.tws)
        fence.pending()

    if diagnostic is not None:
        diagnostic.mark(Stage.LOGIN_CONTEXT)
    identity()
    initial = target_windows(args.pid)
    if len(initial) != 1:
        raise RuntimeError("WINDOW_COUNT_INVALID")
    hwnd = initial[0]

    def verify():
        identity()
        if target_windows(args.pid) != initial:
            raise RuntimeError("WINDOW_CONTEXT_CHANGED")
        identity()

    dll = Path(args.tws).parent / "jre/bin/windowsaccessbridge-64.dll"
    bridge = PaperJAB(dll, profile=PROFILE)
    verify()
    if diagnostic is not None:
        diagnostic.mark(Stage.IPC)
    os.set_handle_inheritable(args.worker, False)
    fd = msvcrt.open_osfhandle(args.worker, os.O_RDONLY | os.O_BINARY)
    with os.fdopen(fd, "rb", buffering=0) as stream, CredentialStore() as store:
        receive_frame(stream, store)
        verify()
        fence.accept_dispatch()
        submit_form(
            bridge, hwnd, verify, fence, store, diagnostic=diagnostic,
            submit_deadline=submit_deadline,
        )
        if diagnostic is not None:
            diagnostic.mark(Stage.SUBMIT_RETURNED)
    # Після Submit тільки спостереження. PRIMARY перевірить RecoveryCycle.
    return await_authenticated_ui(
        bridge, args.pid, identity, diagnostic=diagnostic,
        retry_scan_error=getattr(args, 'test_coexistence', None) is not None,
        settle_windows=getattr(args, 'test_coexistence', None) is not None,
    )


def _settle_post_submit_windows(pid, identity, deadline):
    """G07-05B-05G-50 TEST_ONLY: після кількох вікон чекаємо одного сталого HWND."""
    limit = min(deadline, time.monotonic() + 3.0)
    previous = None
    for _ in range(6):
        if time.monotonic() + 0.5 >= limit:
            break
        time.sleep(0.5)
        if time.monotonic() >= limit:
            break
        identity()
        windows = target_windows(pid)
        if time.monotonic() >= limit or not 1 <= len(windows) <= 8:
            break
        if len(windows) == 1 and windows == previous:
            return windows
        previous = windows if len(windows) == 1 else None
    raise RuntimeError("OPERATOR_REQUIRED_WINDOW_CHANGE")


def await_authenticated_ui(bridge, pid, identity, *, diagnostic=None,
                           retry_scan_error=False, settle_windows=False):
    """TEST_ONLY: один повтор читання JAB після успішного Submit.

    Повтор не виконує input або click. Deadline батьківського job незмінний.
    """
    deadline = time.monotonic() + TIMEOUT
    scan_retried = False
    while time.monotonic() < deadline:
        if diagnostic is not None:
            diagnostic.mark(Stage.POST_SUBMIT_WINDOWS)
        identity()
        windows = target_windows(pid)
        if settle_windows and 2 <= len(windows) <= 8:
            # Лише один перехід за всю фазу, навіть після повтору читання JAB.
            settle_windows = False
            windows = _settle_post_submit_windows(pid, identity, deadline)
        if len(windows) != 1:
            raise RuntimeError("OPERATOR_REQUIRED_WINDOW_CHANGE")
        if diagnostic is not None:
            diagnostic.mark(Stage.POST_SUBMIT_SCAN)
        # Окремо перехоплюємо лише відмову читання; identity/verify не повторюємо
        # після їхніх помилок. ExitStack звільняє retained refs і при відмові.
        # noinspection PyAbstractClass
        with ExitStack() as stack:
            try:
                _, refs, markers, _ = stack.enter_context(
                    scan(bridge, windows[0], "data"),
                )
            except RuntimeError as exc:
                if (
                    not retry_scan_error
                    or scan_retried
                    or exc.args not in (("JAB_ROOT_TIMEOUT",), ("CHILD_UNAVAILABLE",))
                ):
                    raise
                scan_retried = True
                if diagnostic is not None:
                    diagnostic.post_submit_retry(exc.args[0])
            else:
                if diagnostic is not None:
                    diagnostic.post_submit_snapshot(markers, len(refs))
                if authenticated(markers) and len(refs) == 1:
                    if diagnostic is not None:
                        diagnostic.mark(Stage.POST_SUBMIT_VERIFY)
                    identity()
                    if target_windows(pid) != windows:
                        raise RuntimeError("WINDOW_CONTEXT_CHANGED")
                    return 0
        if diagnostic is not None:
            diagnostic.mark(Stage.POST_SUBMIT_WAIT)
        time.sleep(0.5)
    raise RuntimeError("AUTHENTICATED_UI_TIMEOUT")


def worker_status(args):
    """Лише TEST_ONLY coexistence передає фіксований код відмови."""
    diagnostic = (
        WorkerDiagnostic() if getattr(args, 'test_coexistence', None) is not None
        else None
    )
    try:
        if diagnostic is None:
            return worker(args)
        return worker(args, diagnostic=diagnostic)
    # noinspection PyBroadException
    except (Exception, KeyboardInterrupt) as exc:
        return diagnostic.failure(exc) if diagnostic is not None else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=int, required=True)
    for name in ("tws", "gateway", "lge"):
        parser.add_argument(f"--{name}", required=True)
    for name in ("pid", "created", "owner", "owner-created"):
        parser.add_argument(f"--{name}", type=int, required=True)
    add_worker_context(parser)
    parser.add_argument(TEST_SUBMIT_DEADLINE_FLAG, type=float, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.name != "nt":
        return 2
    return worker_status(args)


if __name__ == "__main__":
    raise SystemExit(main())
