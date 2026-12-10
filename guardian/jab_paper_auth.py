"""G05-15: одноразова авторизація Paper; не частина supervisor."""

import argparse
import ctypes as c
import getpass
import os
import subprocess
import sys
import time
import warnings
from pathlib import Path

from guardian.guardian_credentials import CredentialStore
from guardian.jab_text_smoke import states
from guardian.java_access_bridge import (
    CONTROLS,
    ERROR_CODES,
    I32,
    JOBJECT,
    ActionInfo,
    NativeJAB,
    _bind,
    discover,
    login_window,
    select_target,
)
from guardian.LGE_Guardian import DEFAULT_GATEWAY, DEFAULT_LGE, resolve_profiles
from guardian.process_monitor import current_session_id
from guardian.windows_backend import WindowsBackend

PROFILE = "IB_GATEWAY"
PAPER_PORT = 4002
LIVE_PORT = 4001
FIELDS = ("Username", "Password")
BUTTON = "Paper Log In"
SAFE_ERRORS = ERROR_CODES | frozenset(
    {
        "INVALID_TEXT_LENGTH",
        "CONTROLS_INCOMPLETE",
        "PAPER_MODE_REQUIRED",
        "FIELD_NOT_EDITABLE",
        "LOGIN_BUTTON_HIDDEN",
        "LOGIN_BUTTON_ALREADY_ENABLED",
        "LOGIN_ACTION_UNKNOWN",
        "FIELD_SET_FAILED",
        "LOGIN_BUTTON_NOT_ENABLED",
        "CLICK_OUTCOME_UNKNOWN",
        "MANUAL_CLEAR_REQUIRED",
        "LIVE_PORT_NOT_CLEAR",
        "PAPER_PORT_CONFLICT",
        "PORT_NOT_CLEAR",
        "LGE_PROCESS_PRESENT",
    }
)


class ActionsToDo(c.Structure):
    _fields_ = [("actionsCount", I32), ("actions", ActionInfo * 32)]


class PaperJAB(NativeJAB):
    def __init__(self, dll, *, profile="IB_GATEWAY"):
        super().__init__(dll, profile=profile)
        self._set_text = _bind(
            self._lib, "setTextContents", I32, I32, JOBJECT, c.c_wchar_p
        )
        self._do_action = _bind(
            self._lib,
            "doAccessibleActions",
            I32,
            I32,
            JOBJECT,
            c.POINTER(ActionsToDo),
            c.POINTER(I32),
        )

    def write(self, vm, ref, value):
        # The transient Python Unicode object cannot be reliably wiped.
        # Native writable buffer is wiped even when the call fails.
        text = str(value, "utf-8", errors="strict")
        if "\0" in text or sum(1 + (ord(ch) > 65535) for ch in text) > 1023:
            raise ValueError("INVALID_TEXT_LENGTH")
        buf = c.create_unicode_buffer(text)
        del text
        try:
            self.pump()
            return bool(self._set_text(vm, ref, buf))
        finally:
            c.memset(c.addressof(buf), 0, c.sizeof(buf))

    def click(self, vm, ref):
        data = ActionsToDo()
        data.actionsCount = 1
        for idx, char in enumerate("click"):
            data.actions[0].name[idx] = ord(char)
        failure = I32(-1)
        self.pump()
        return bool(self._do_action(vm, ref, c.byref(data), c.byref(failure)))


def guard_mode(api, vm, refs, verify):
    verify()
    if set(refs) != set(CONTROLS):
        raise RuntimeError("CONTROLS_INCOMPLETE")
    for mode_name in ("IB API", "Paper Trading", "FIX CTCI", "Live Trading"):
        current = states(api, vm, refs[mode_name], mode_name)
        expected = mode_name in ("IB API", "Paper Trading")
        if ("checked" in current) != expected or "showing" not in current:
            raise RuntimeError("PAPER_MODE_REQUIRED")


def guard_field(api, vm, refs, verify, field_name):
    guard_mode(api, vm, refs, verify)
    current = states(api, vm, refs[field_name], field_name)
    if not {"editable", "enabled", "showing"}.issubset(current):
        raise RuntimeError("FIELD_NOT_EDITABLE")


def button_enabled(api, vm, refs, verify):
    guard_mode(api, vm, refs, verify)
    current = states(api, vm, refs[BUTTON], BUTTON)
    if "showing" not in current:
        raise RuntimeError("LOGIN_BUTTON_HIDDEN")
    return "enabled" in current


def preflight(api, vm, refs, verify):
    for field_name in FIELDS:
        guard_field(api, vm, refs, verify, field_name)
    if button_enabled(api, vm, refs, verify):
        raise RuntimeError("LOGIN_BUTTON_ALREADY_ENABLED")
    if api.actions(vm, refs[BUTTON]) != ("click",):
        raise RuntimeError("LOGIN_ACTION_UNKNOWN")


def submit_once(api, vm, refs, verify, store, *, wait_seconds=5):
    """Submit at most once; never clear fields after an attempted click."""
    preflight(api, vm, refs, verify)
    attempted = []
    clicked = False
    try:
        with store.borrow(PROFILE) as values:
            for field_name, value in zip(FIELDS, values, strict=True):
                guard_field(api, vm, refs, verify, field_name)
                attempted.append(field_name)
                if not api.write(vm, refs[field_name], value):
                    raise RuntimeError("FIELD_SET_FAILED")
                print(f"{field_name}: SET_OK", flush=True)
        deadline = time.monotonic() + wait_seconds
        while not button_enabled(api, vm, refs, verify):
            if time.monotonic() >= deadline:
                raise RuntimeError("LOGIN_BUTTON_NOT_ENABLED")
            time.sleep(0.05)
        if api.actions(vm, refs[BUTTON]) != ("click",):
            raise RuntimeError("LOGIN_ACTION_UNKNOWN")
        if not button_enabled(api, vm, refs, verify):
            raise RuntimeError("LOGIN_BUTTON_NOT_ENABLED")
        verify()
        clicked = True  # A failed return is still an attempted action.
        print("Paper Log In: CLICK_ATTEMPTED", flush=True)
        if not api.click(vm, refs[BUTTON]):
            raise RuntimeError("CLICK_OUTCOME_UNKNOWN")
        print("Paper Log In: CLICK_REPORTED", flush=True)
    finally:
        if not clicked:
            failed = False
            for field_name in reversed(attempted):
                try:
                    guard_field(api, vm, refs, verify, field_name)
                    if not api.write(vm, refs[field_name], b""):
                        failed = True
                except (OSError, RuntimeError, ValueError):
                    failed = True
            if failed:
                raise RuntimeError("MANUAL_CLEAR_REQUIRED")


def observe_port(backend, target, verify, *, wait_seconds=90):
    """Passive evidence only; no API client connection or order."""
    deadline = time.monotonic() + wait_seconds
    while True:
        verify()
        if backend.listener_status(LIVE_PORT, target.pid) != "NOT_LISTENING":
            raise RuntimeError("LIVE_PORT_NOT_CLEAR")
        status = backend.listener_status(PAPER_PORT, target.pid)
        if status == "LISTENING_OWNED":
            return "PAPER_LISTENER_OBSERVED"
        if status != "NOT_LISTENING":
            raise RuntimeError("PAPER_PORT_CONFLICT")
        if time.monotonic() >= deadline:
            return "WAIT_AUTH_OR_API"
        time.sleep(0.5)


def read_secret(prompt):
    with warnings.catch_warnings():
        warnings.simplefilter("error", getpass.GetPassWarning)
        return bytearray(getpass.getpass(prompt), "utf-8")


def collect(store):
    username = bytearray()
    password = bytearray()
    try:
        username = read_secret("Paper username (hidden): ")
        password = read_secret("Paper password (hidden): ")
        store.put(PROFILE, username, password)
    finally:
        for buf in (username, password):
            buf[:] = b"\x00" * len(buf)


def worker(args):
    profiles, _ = resolve_profiles(args.config, {PROFILE: args.gateway})
    path = profiles[PROFILE] or DEFAULT_GATEWAY
    backend = WindowsBackend([path])
    target = select_target(backend, path)
    lge_backend = WindowsBackend([profiles["LGE"] or DEFAULT_LGE, DEFAULT_LGE])
    hwnd = login_window(target.pid)

    def identity():
        if lge_backend.snapshot():
            raise RuntimeError("LGE_PROCESS_PRESENT")
        if (
            select_target(backend, path) != target
            or current_session_id() != target.session_id
        ):
            raise RuntimeError("TARGET_CHANGED")

    def verify():
        identity()
        if login_window(target.pid) != hwnd:
            raise RuntimeError("TARGET_CHANGED")
        for port in (PAPER_PORT, LIVE_PORT):
            if backend.listener_status(port, target.pid) != "NOT_LISTENING":
                raise RuntimeError("PORT_NOT_CLEAR")

    verify()
    dll = Path(path).parent / "jre" / "bin" / "windowsaccessbridge-64.dll"
    api = PaperJAB(dll)
    vm, root = api.root(hwnd)

    def login(_metadata, refs):
        preflight(api, vm, refs, verify)
        print("PAPER_PREFLIGHT_OK", flush=True)
        with CredentialStore() as store:
            collect(store)
            submit_once(api, vm, refs, verify, store)

    discover(api, vm, root, on_controls=login)
    result = observe_port(backend, target, identity)
    print(f"G05-15 {result}", flush=True)
    print("VERIFY_GATEWAY_UI; NO_RETRY; NO_API_CONNECTION", flush=True)
    return 0 if result == "PAPER_LISTENER_OBSERVED" else 3


def main():
    parser = argparse.ArgumentParser(description="G05-15 PAPER TEST_ONLY")
    parser.add_argument("--config")
    parser.add_argument("--gateway")
    parser.add_argument("--confirm-isolated-empty-paper", action="store_true")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if (
        os.name != "nt"
        or not args.confirm_isolated_empty_paper
        or os.environ.get("COMPUTERNAME", "").upper() != "LAVRUK-YURE"
        or not sys.stdin.isatty()
    ):
        print("G05-15 BLOCKED: LAVRUK_CONSOLE_AND_CONFIRMATION_REQUIRED")
        return 2
    if args.worker:
        try:
            return worker(args)
        except (Exception, KeyboardInterrupt) as exc:
            # Privacy boundary: never emit arbitrary exception contents.
            print("G05-15 BLOCKED_OR_OUTCOME_UNKNOWN; CHECK_UI; NO_RETRY")
            if isinstance(exc, RuntimeError) and str(exc) in SAFE_ERRORS:
                print(str(exc))
            return 2
    print("G05-15 TEST_ONLY; 240s TOTAL TIMEOUT; NO_AUTO_RETRY", flush=True)
    try:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "guardian.jab_paper_auth",
                *sys.argv[1:],
                "--worker",
            ],
            timeout=240,
            check=False,
        ).returncode
    except (subprocess.TimeoutExpired, KeyboardInterrupt, OSError):
        print("G05-15 INTERRUPTED; CHECK_UI_AND_CLEAR_IF_NEEDED; NO_RETRY")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
