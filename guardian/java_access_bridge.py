"""G05-08: пасивна діагностика метаданих форми входу Gateway."""

import argparse
import ctypes as c
import hashlib
import os
import time
from collections.abc import Callable
from ctypes import wintypes as w
from pathlib import Path
from typing import cast

from guardian.guardian_config import executable_key
from guardian.LGE_Guardian import DEFAULT_GATEWAY, resolve_profiles
from guardian.process_monitor import current_session_id
from guardian.windows_backend import WindowsBackend

I32 = c.c_int32
JOBJECT = c.c_int64
WCHAR = c.c_uint16
GATEWAY_DLL_SHA256 = "89796fc380935c82058b48b5d67eaa8f4218234eb89ca063546a94f837cc49d8"
TWS_DLL_SHA256 = "e8095e75de0fcd53eacc55c302b37f391cd43522eb5f8876e038d72a8caf5ed5"
CONTROLS = {
    "IB API": "toggle button",
    "FIX CTCI": "toggle button",
    "Paper Trading": "toggle button",
    "Live Trading": "toggle button",
    "Username": "text",
    "Password": "password text",
    "Paper Log In": "push button",
}
ERROR_CODES = frozenset(
    (
        "TARGET_ABSENT_OR_AMBIGUOUS",
        "TARGET_IDENTITY_MISMATCH",
        "TREE_LIMIT",
        "CHILD_COUNT_INVALID",
        "DUPLICATE_CONTROL",
        "CHILD_UNAVAILABLE",
        "ROOT_UNAVAILABLE",
        "JAB_DLL_HASH_MISMATCH",
        "JAB_PROFILE_UNKNOWN",
        "JAB_QUIT",
        "JAB_ROOT_TIMEOUT",
        "CONTEXT_INFO_FAILED",
        "ACTION_COUNT_INVALID",
        "LOGIN_WINDOW_ABSENT_OR_AMBIGUOUS",
        "TARGET_CHANGED",
    )
)
STATES = frozenset(
    (
        "enabled",
        "editable",
        "visible",
        "showing",
        "checked",
        "selected",
        "focusable",
        "focused",
        "active",
        "pressed",
    )
)


class ContextInfo(c.Structure):
    """Windows layout from AccessBridgePackages.h, fixed width on every OS."""

    _fields_ = [
        ("name", WCHAR * 1024),
        ("description", WCHAR * 1024),
        ("role", WCHAR * 256),
        ("role_en_US", WCHAR * 256),
        ("states", WCHAR * 256),
        ("states_en_US", WCHAR * 256),
        ("indexInParent", I32),
        ("childrenCount", I32),
        ("x", I32),
        ("y", I32),
        ("width", I32),
        ("height", I32),
        ("accessibleComponent", I32),
        ("accessibleAction", I32),
        ("accessibleSelection", I32),
        ("accessibleText", I32),
        ("accessibleInterfaces", I32),
    ]


class ActionInfo(c.Structure):
    _fields_ = [("name", WCHAR * 256)]


class Actions(c.Structure):
    _fields_ = [("actionsCount", I32), ("actionInfo", ActionInfo * 256)]


def _decode(buf):
    return bytes(buf).decode("utf-16-le", errors="replace").split("\0", 1)[0]


def _bind(lib, name, result, *args):
    func = getattr(lib, name)
    func.restype = result
    func.argtypes = args
    return func


def select_target(backend, path):
    """Reject ambiguity, including duplicate instances in other sessions."""
    entries = backend.snapshot()
    if backend.session_id <= 0 or len(entries) != 1:
        raise RuntimeError("TARGET_ABSENT_OR_AMBIGUOUS")
    target = entries[0]
    if (
        executable_key(target.executable) != executable_key(path)
        or target.session_id != backend.session_id
    ):
        raise RuntimeError("TARGET_IDENTITY_MISMATCH")
    return target


def discover(
    api, vm, root, *, max_nodes=4096, max_depth=40, on_controls=None
):
    """Consume root reference; release every acquired reference on all paths."""
    found = {}
    retained = {}
    count = 0

    def visit(ref, depth):
        nonlocal count
        keep = False
        try:
            count += 1
            if count > max_nodes or depth > max_depth:
                raise RuntimeError("TREE_LIMIT")
            info = api.info(vm, ref)

            if not 0 <= info.childrenCount <= max_nodes:
                raise RuntimeError("CHILD_COUNT_INVALID")

            name = _decode(info.name)
            role = _decode(info.role_en_US)
            if CONTROLS.get(name) == role:
                if name in found:
                    raise RuntimeError("DUPLICATE_CONTROL")
                states = _decode(info.states_en_US).split(",")
                found[name] = {
                    "role": role,
                    "states": sorted(STATES.intersection(s.strip() for s in states)),
                    "text": bool(info.accessibleText),
                    "action": bool(info.accessibleAction),
                    "actions": (api.actions(vm, ref) if info.accessibleAction else ()),
                }
                if on_controls is not None:
                    retained[name] = ref
                    keep = True
            for idx in range(info.childrenCount):
                child = api.child(vm, ref, idx)
                if not child:
                    raise RuntimeError("CHILD_UNAVAILABLE")
                visit(child, depth + 1)
        finally:
            if not keep:
                api.release(vm, ref)

    if not root:
        raise RuntimeError("ROOT_UNAVAILABLE")
    try:
        visit(root, 0)
        if on_controls is not None:
            on_controls(found, retained)
        return found
    finally:
        for retained_ref in retained.values():
            api.release(vm, retained_ref)


def expected_dll_hash(profile):
    """Дозволений SHA256 визначається конкретним профілем, не шляхом DLL."""
    if profile == "IB_GATEWAY":
        return GATEWAY_DLL_SHA256
    if profile == "TWS":
        return TWS_DLL_SHA256
    raise RuntimeError("JAB_PROFILE_UNKNOWN")


class NativeJAB:
    """Only metadata exports are bound; no text retrieval or mutation methods."""

    def __init__(self, dll, *, profile="IB_GATEWAY"):
        expected_hash = expected_dll_hash(profile)
        if os.name != "nt" or c.sizeof(c.c_void_p) != 8:
            raise OSError("Windows x64 required")
        dll = Path(dll).resolve(strict=True)
        if hashlib.sha256(dll.read_bytes()).hexdigest() != expected_hash:
            raise RuntimeError("JAB_DLL_HASH_MISMATCH")
        self._lib = c.CDLL(str(dll), winmode=0x1100)
        self._user = c.WinDLL("user32", use_last_error=True)
        self._run = _bind(self._lib, "Windows_run", None)
        self._is_java = _bind(self._lib, "isJavaWindow", I32, w.HWND)
        self._root = _bind(
            self._lib,
            "getAccessibleContextFromHWND",
            I32,
            w.HWND,
            c.POINTER(I32),
            c.POINTER(JOBJECT),
        )
        self._info = _bind(
            self._lib,
            "getAccessibleContextInfo",
            I32,
            I32,
            JOBJECT,
            c.POINTER(ContextInfo),
        )
        self._child = _bind(
            self._lib,
            "getAccessibleChildFromContext",
            JOBJECT,
            I32,
            JOBJECT,
            I32,
        )
        self._release = _bind(self._lib, "releaseJavaObject", None, I32, JOBJECT)
        self._actions = _bind(
            self._lib,
            "getAccessibleActions",
            I32,
            I32,
            JOBJECT,
            c.POINTER(Actions),
        )
        self._peek = _bind(
            self._user,
            "PeekMessageW",
            w.BOOL,
            c.POINTER(w.MSG),
            w.HWND,
            w.UINT,
            w.UINT,
            w.UINT,
        )
        self._translate = _bind(
            self._user,
            "TranslateMessage",
            w.BOOL,
            c.POINTER(w.MSG),
        )
        self._dispatch = _bind(
            self._user,
            "DispatchMessageW",
            c.c_ssize_t,
            c.POINTER(w.MSG),
        )
        self._run()

    def pump(self):
        msg = w.MSG()
        for _ in range(256):
            if not self._peek(c.byref(msg), None, 0, 0, 1):
                break
            if msg.message == 0x12:  # WM_QUIT
                raise RuntimeError("JAB_QUIT")
            self._translate(c.byref(msg))
            self._dispatch(c.byref(msg))

    def root(self, hwnd):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            self.pump()
            if self._is_java(hwnd):
                vm = I32()
                ref = JOBJECT()
                if self._root(hwnd, c.byref(vm), c.byref(ref)) and ref.value:
                    return vm.value, ref.value
                if ref.value:
                    self.release(vm.value, ref.value)
            time.sleep(0.05)
        raise RuntimeError("JAB_ROOT_TIMEOUT")

    def info(self, vm, ref):
        self.pump()
        info = ContextInfo()
        if not self._info(vm, ref, c.byref(info)):
            raise RuntimeError("CONTEXT_INFO_FAILED")
        return info

    def child(self, vm, ref, index):
        self.pump()
        return self._child(vm, ref, index)

    def release(self, vm, ref):
        self._release(vm, ref)

    def actions(self, vm, ref):
        self.pump()
        data = Actions()
        if not self._actions(vm, ref, c.byref(data)):
            return ("UNKNOWN",)
        if not 0 <= data.actionsCount <= 256:
            raise RuntimeError("ACTION_COUNT_INVALID")
        # Do not expose arbitrary strings from external applications.
        return tuple(
            "click" if _decode(data.actionInfo[i].name) == "click" else "OTHER"
            for i in range(data.actionsCount)
        )


def login_window(pid):
    user = c.WinDLL("user32", use_last_error=True)
    callback_type = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    get_pid = _bind(
        user,
        "GetWindowThreadProcessId",
        w.DWORD,
        w.HWND,
        c.POINTER(w.DWORD),
    )
    get_title = _bind(user, "GetWindowTextW", c.c_int, w.HWND, w.LPWSTR, c.c_int)
    visible = _bind(user, "IsWindowVisible", w.BOOL, w.HWND)
    enum = _bind(user, "EnumWindows", w.BOOL, callback_type, w.LPARAM)
    matches = []

    def callback(hwnd, _param):
        owner = w.DWORD()
        get_pid(hwnd, c.byref(owner))
        if owner.value == pid and visible(hwnd):
            buf = c.create_unicode_buffer(256)
            get_title(hwnd, buf, len(buf))
            if buf.value == "IBKR Gateway":
                matches.append(hwnd)
        return True

    make_callback = cast(
        Callable[[Callable[..., bool]], object],
        cast(object, callback_type),
    )
    enum_callback = make_callback(callback)
    if not enum(enum_callback, 0) or len(matches) != 1:
        raise RuntimeError("LOGIN_WINDOW_ABSENT_OR_AMBIGUOUS")
    return matches[0]


def main():
    parser = argparse.ArgumentParser(description="G05-08 READ_ONLY JAB diagnostics")
    parser.add_argument("--config")
    parser.add_argument("--gateway")
    args = parser.parse_args()
    try:
        profiles, _ = resolve_profiles(args.config, {"IB_GATEWAY": args.gateway})
        path = profiles["IB_GATEWAY"] or DEFAULT_GATEWAY
        backend = WindowsBackend([path])
        target = select_target(backend, path)
        hwnd = login_window(target.pid)
        dll = Path(path).parent / "jre" / "bin" / "windowsaccessbridge-64.dll"
        api = NativeJAB(dll)
        if (
            select_target(backend, path) != target
            or current_session_id() != target.session_id
            or login_window(target.pid) != hwnd
        ):
            raise RuntimeError("TARGET_CHANGED")
        vm, root = api.root(hwnd)
        found = discover(api, vm, root)
        if (
            select_target(backend, path) != target
            or current_session_id() != target.session_id
            or login_window(target.pid) != hwnd
        ):
            raise RuntimeError("TARGET_CHANGED")
        print("G05-08 READ_ONLY")
        print(f"PID={target.pid} SESSION={target.session_id}")
        for name in CONTROLS:
            print(f'{name}: {found.get(name, "MISSING")}')
        print("controls_found=", len(found), sep="")
        print("credential_reads=0 input_actions=0 broker_requests=0")
        return 0 if len(found) == len(CONTROLS) else 2
    except (OSError, ValueError, RuntimeError, AttributeError, KeyError) as exc:
        # Never emit arbitrary exception contents from external UI/configuration.
        print(f"G05-08 BLOCKED: {type(exc).__name__}")
        if isinstance(exc, RuntimeError) and str(exc) in ERROR_CODES:
            print(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
