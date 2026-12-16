"""G06-31E3B: TWS Paper, один активний worker на транзакцію RecoveryCycle.

Батько володіє AuthFence, worker лише читає PENDING. За замовчуванням
штатна точка входу Guardian не використовує цей адаптер.
"""

import argparse
import ctypes as c
import os
import sqlite3
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path

from guardian.active_auth_executor import exchange_active
from guardian.guardian_credentials import CredentialStore
from guardian.jab_paper_auth import PaperJAB
from guardian.jab_protected_input import MAX_FIELD, transfer_field
from guardian.jab_ready_probe import target_windows
from guardian.java_access_bridge import STATES, _decode
from guardian.LGE_Guardian import DEFAULT_GATEWAY, DEFAULT_LGE
from guardian.native_recovery import verify_target
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.recovery_worker_context import add_worker_context, worker_context
from guardian.tws_form import FORM_CANDIDATE, Control, check_form
from guardian.tws_native_recovery import (
    BUTTON_ROLES,
    PROFILE,
    REQUIRED,
    NativeTwsRecoveryAdapter,
)
from guardian.tws_protected_submit import ProtectedSubmit
from guardian.tws_ready_probe import authenticated, meta, scan
from guardian.windows_backend import WindowsBackend
from guardian.worker_ipc import HEADER, read_exact, wipe
from guardian.worker_job import BOOL, JobAPI, require

MAGIC = b"LGET"
TIMEOUT = 60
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
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=1.0)
        ) as db:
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
        str(exe),
        "-I",
        "-c",
        bootstrap,
        str(Path(__file__).resolve().parent.parent),
        "--worker",
        str(handle),
        "--tws",
        path,
        "--gateway",
        gateway,
        "--lge",
        lge,
        "--pid",
        str(guard.target.pid),
        "--created",
        str(guard.target.created),
        "--owner",
        str(guard.owner_pid),
        "--owner-created",
        str(guard.owner.created),
    ]


class ActiveTwsRecoveryAdapter(NativeTwsRecoveryAdapter):
    """Явно активований адаптер; тільки процес, запущений цим Guardian."""

    def __init__(
        self,
        backend,
        path,
        fence,
        *,
        gateway,
        lge,
        api=None,
        exchange=exchange_active,
        allow_submit=False,
    ):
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
                    handle,
                    guard,
                    self.path,
                    self.gateway,
                    self.lge,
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
                controls.append(
                    Control(
                        name,
                        role,
                        frozenset(STATES & states),
                        bool(info.accessibleAction),
                    )
                )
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
        if (
            len(buttons) != 1
            or set(refs) != set(FIELDS.values())
            or check_form(tuple(controls), tuple(fields)) != FORM_CANDIDATE
        ):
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


def submit_form(api, hwnd, verify, fence, store):
    """Одна спроба; очищення тільки до фактичного натискання."""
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
                attempted.append(field)
            api.pump()
            # Передаємо саме нативний setter, без копіювання credentials у str.
            # noinspection PyProtectedMember
            if not transfer_field(
                store,
                fence,
                verify,
                api._set_text,
                vm,
                ref,
                field,
                profile=PROFILE,
                clear=clear,
            ):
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
            if (
                role != "push button"
                or not info.accessibleAction
                or _decode(info.name) != "Paper Log In"
                or not {"enabled", "showing", "visible"} <= states
                or api.actions(vm, ref) != ("click",)
            ):
                raise RuntimeError("LOGIN_BUTTON_CHANGED")
            verify()
            if clicked or not fence.pending():
                raise RuntimeError("SUBMIT_BLOCKED")
            clicked = True
            return bool(api.click(vm, ref))

    if enabled():
        raise RuntimeError("LOGIN_BUTTON_ALREADY_ENABLED")
    try:
        for field_name in FIELDS:
            write(field_name)
        wait_enabled(True)
        if not model.confirm_input(True):
            raise RuntimeError("INPUT_CONFIRMATION_BLOCKED")
        store.clear(PROFILE)
        if not model.submit(verify, observe, click):
            raise RuntimeError("PROTECTED_SUBMIT_BLOCKED")
    finally:
        try:
            if not clicked:
                failed = False
                for field_name in reversed(attempted):
                    try:
                        write(field_name, clear=True)
                    # noinspection PyBroadException
                    except Exception:  # noqa
                        failed = True
                if failed:
                    raise RuntimeError("MANUAL_CLEAR_REQUIRED")
                if attempted:
                    wait_enabled(False)
        finally:
            store.clear(PROFILE)


def worker(args):
    import msvcrt

    if args.owner != os.getppid() or args.worker <= 0:
        raise RuntimeError("OWNER_CHANGED")
    api = WindowsIdentityAPI()
    paths = [args.tws, args.gateway, args.lge, DEFAULT_GATEWAY, DEFAULT_LGE]
    if getattr(args, "test_coexistence", None) is not None:
        # Повний inventory перевіряє coexist; локальний backend лише для JAB.
        paths = [args.tws]
    backend = WindowsBackend(paths)
    guard = IdentityGuard(api, PROFILE, args.tws, args.pid, owner_pid=args.owner)
    own = api.read(os.getpid())
    if (
        own.sid != guard.owner.sid
        or own.session_id != guard.owner.session_id
        or guard.owner.created != args.owner_created
        or guard.target.created != args.created
    ):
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
    os.set_handle_inheritable(args.worker, False)
    fd = msvcrt.open_osfhandle(args.worker, os.O_RDONLY | os.O_BINARY)
    with os.fdopen(fd, "rb", buffering=0) as stream, CredentialStore() as store:
        receive_frame(stream, store)
        verify()
        fence.accept_dispatch()
        submit_form(bridge, hwnd, verify, fence, store)
    # Після Submit тільки спостереження. PRIMARY перевірить RecoveryCycle.
    deadline = time.monotonic() + TIMEOUT
    while time.monotonic() < deadline:
        identity()
        windows = target_windows(args.pid)
        if len(windows) != 1:
            raise RuntimeError("OPERATOR_REQUIRED_WINDOW_CHANGE")
        with scan(bridge, windows[0], "data") as (_, refs, markers, _):
            if authenticated(markers) and len(refs) == 1:
                identity()
                if target_windows(args.pid) != windows:
                    raise RuntimeError("WINDOW_CONTEXT_CHANGED")
                return 0
        time.sleep(0.5)
    raise RuntimeError("AUTHENTICATED_UI_TIMEOUT")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", type=int, required=True)
    for name in ("tws", "gateway", "lge"):
        parser.add_argument(f"--{name}", required=True)
    for name in ("pid", "created", "owner", "owner-created"):
        parser.add_argument(f"--{name}", type=int, required=True)
    add_worker_context(parser)
    args = parser.parse_args()
    if os.name != "nt":
        return 2
    try:
        return worker(args)
    except (Exception, KeyboardInterrupt):
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
