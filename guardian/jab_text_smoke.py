"""G05-13: одноразовий тест введення синтетичних даних, без входу."""

import argparse
import ctypes as c
import time
from pathlib import Path

from guardian.java_access_bridge import (
    CONTROLS,
    ERROR_CODES,
    I32,
    JOBJECT,
    NativeJAB,
    _bind,
    _decode,
    discover,
    login_window,
    select_target,
)
from guardian.LGE_Guardian import DEFAULT_GATEWAY, resolve_profiles
from guardian.process_monitor import current_session_id
from guardian.windows_backend import WindowsBackend

TEST_VALUES = {"Username": "GuardianTest", "Password": "GuardianTestOnly123"}


class SmokeJAB(NativeJAB):
    """Тільки синтетичні значення або очищення; без дій кнопок."""

    def __init__(self, dll, *, profile="IB_GATEWAY"):
        super().__init__(dll, profile=profile)
        self._set_text = _bind(
            self._lib, "setTextContents", I32, I32, JOBJECT, c.c_wchar_p
        )

    def write_test(self, vm, ref, name, *, clear=False):
        value = "" if clear else TEST_VALUES[name]
        self.pump()
        return bool(self._set_text(vm, ref, value))


def states(api, vm, ref, name):
    info = api.info(vm, ref)
    if _decode(info.name) != name or _decode(info.role_en_US) != CONTROLS[name]:
        raise RuntimeError("CONTROL_CHANGED")
    return set(s.strip() for s in _decode(info.states_en_US).split(","))


def run_smoke(api, vm, refs, verify_target, *, wait_seconds=5.0):
    """Перевірити переходи стану кнопки; вміст полів не читається."""
    if set(refs) != set(CONTROLS):
        raise RuntimeError("CONTROLS_INCOMPLETE")

    def mode_guard():
        verify_target()
        for mode_name in ("IB API", "Paper Trading", "FIX CTCI", "Live Trading"):
            current = states(api, vm, refs[mode_name], mode_name)
            expected = mode_name in ("IB API", "Paper Trading")
            if ("checked" in current) != expected or "showing" not in current:
                raise RuntimeError("PAPER_MODE_REQUIRED")

    def field_guard(field_name):
        mode_guard()
        current = states(api, vm, refs[field_name], field_name)
        if not {"editable", "enabled", "showing"}.issubset(current):
            raise RuntimeError("FIELD_NOT_EDITABLE")

    def button_enabled():
        mode_guard()
        current = states(api, vm, refs["Paper Log In"], "Paper Log In")
        if "showing" not in current:
            raise RuntimeError("LOGIN_BUTTON_HIDDEN")
        return "enabled" in current

    def wait_button(expected):
        deadline = time.monotonic() + wait_seconds
        while True:
            if button_enabled() == expected:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    # Disabled is necessary but not sufficient for two empty fields.
    # The operator explicitly confirms both are empty before execution.
    for name in TEST_VALUES:
        field_guard(name)
    if button_enabled():
        raise RuntimeError("LOGIN_BUTTON_ALREADY_ENABLED")
    attempted = []
    try:
        for name in TEST_VALUES:
            field_guard(name)
            attempted.append(name)
            if not api.write_test(vm, refs[name], name):
                raise RuntimeError(f"{name.upper()}_SET_FAILED")
            print(f"{name}: SET_OK", flush=True)
        if not wait_button(True):
            raise RuntimeError("LOGIN_BUTTON_NOT_ENABLED")
        print("Paper Log In: ENABLED", flush=True)
    finally:
        failed = False
        for name in reversed(attempted):
            try:
                field_guard(name)
                if not api.write_test(vm, refs[name], name, clear=True):
                    raise RuntimeError("CLEAR_FAILED")
                print(f"{name}: CLEAR_OK", flush=True)
            except (OSError, RuntimeError, ValueError):
                failed = True
                print(f"{name}: CLEAR_UNCONFIRMED", flush=True)
        if failed:
            raise RuntimeError("MANUAL_CLEAR_REQUIRED")
        if attempted and not wait_button(False):
            raise RuntimeError("MANUAL_CLEAR_REQUIRED")
        if attempted:
            print("Paper Log In: DISABLED", flush=True)


SAFE_ERRORS = frozenset(
    {
        "CONTROLS_INCOMPLETE",
        "CONTROL_CHANGED",
        "PAPER_MODE_REQUIRED",
        "FIELD_NOT_EDITABLE",
        "LOGIN_BUTTON_HIDDEN",
        "LOGIN_BUTTON_ALREADY_ENABLED",
        "USERNAME_SET_FAILED",
        "PASSWORD_SET_FAILED",
        "LOGIN_BUTTON_NOT_ENABLED",
        "MANUAL_CLEAR_REQUIRED",
        "TARGET_CHANGED",
    }
)


def main():
    parser = argparse.ArgumentParser(description="G05-13 TEST_ONLY, no login")
    parser.add_argument("--config")
    parser.add_argument("--gateway")
    parser.add_argument("--confirm-empty-paper", action="store_true")
    args = parser.parse_args()
    if not args.confirm_empty_paper:
        print("G05-13 BLOCKED: CONFIRM_EMPTY_PAPER_REQUIRED")
        return 2
    try:
        profiles, _ = resolve_profiles(args.config, {"IB_GATEWAY": args.gateway})
        path = profiles["IB_GATEWAY"] or DEFAULT_GATEWAY
        backend = WindowsBackend([path])
        target = select_target(backend, path)
        hwnd = login_window(target.pid)
        dll = Path(path).parent / "jre" / "bin" / "windowsaccessbridge-64.dll"
        api = SmokeJAB(dll)

        def verify_target():
            if (
                select_target(backend, path) != target
                or current_session_id() != target.session_id
                or login_window(target.pid) != hwnd
            ):
                raise RuntimeError("TARGET_CHANGED")

        verify_target()
        vm, root = api.root(hwnd)

        def smoke(_metadata, refs):
            run_smoke(api, vm, refs, verify_target)

        print("G05-13 TEST_ONLY", flush=True)
        discover(api, vm, root, on_controls=smoke)
        verify_target()
        print("G05-13 PASS: SET_AND_CLEAR_REPORTED; VISUAL_CHECK_REQUIRED")
        print("credential_value_reads=0 login_actions=0 broker_requests=0")
        return 0
    except (OSError, ValueError, RuntimeError, AttributeError, KeyError) as exc:
        print(f"G05-13 BLOCKED: {type(exc).__name__}")
        if isinstance(exc, RuntimeError) and str(exc) in (SAFE_ERRORS | ERROR_CODES):
            print(str(exc))
        print("VISUAL_CHECK_REQUIRED: ensure both fields are empty")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
