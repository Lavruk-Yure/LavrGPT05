"""G06-29B TEST_ONLY: синтетичне введення TWS, без входу.

SmokeJAB не має методу натискання кнопки. Значення полів не читаються.
"""

import argparse
import time
from contextlib import contextmanager
from pathlib import Path

import guardian.java_access_bridge as jab
from guardian.jab_ready_probe import target_windows
from guardian.jab_text_smoke import SmokeJAB
from guardian.LGE_Guardian import DEFAULT_LGE
from guardian.native_recovery import verify_target
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.tests.g06_28_native_test_only import (
    BUTTON_ROLES,
    GATEWAY,
    PATH,
    REQUIRED,
    TWS_DLL_SHA256,
    decode_metadata,
)
from guardian.tws_form import FORM_CANDIDATE, Control, check_form
from guardian.windows_backend import WindowsBackend

FIELD_ROLES = {"Username": "text", "Password": "password text"}


def metadata(info):
    role = decode_metadata(info.role_en_US)
    states = frozenset(
        item.strip() for item in decode_metadata(info.states_en_US).split(",")
    )
    return role, states


@contextmanager
def scan(api, hwnd):
    """Зберігає лише посилання на поля; кнопки не зберігає."""
    controls = []
    fields = []
    retained = {}
    count = 0
    vm, root = api.root(hwnd)

    def visit(ref, depth):
        nonlocal count
        keep = False
        try:
            count += 1
            if count > 4096 or depth > 40:
                raise RuntimeError("TREE_LIMIT")
            info = api.info(vm, ref)
            role, states = metadata(info)
            if role in BUTTON_ROLES:
                controls.append(
                    Control(
                        decode_metadata(info.name),
                        role,
                        frozenset(jab.STATES.intersection(states)),
                        bool(info.accessibleAction),
                    )
                )
            if "editable" in states and "showing" in states:
                valid = REQUIRED.issubset(states)
                fields.append((role, valid))
                if valid and role in FIELD_ROLES.values():
                    if role in retained:
                        raise RuntimeError("DUPLICATE_FIELD")
                    retained[role] = ref
                    keep = True
            if not 0 <= info.childrenCount <= 4096:
                raise RuntimeError("CHILD_COUNT_INVALID")
            for index in range(info.childrenCount):
                child = api.child(vm, ref, index)
                if not child:
                    raise RuntimeError("CHILD_UNAVAILABLE")
                visit(child, depth + 1)
        finally:
            if not keep:
                api.release(vm, ref)

    try:
        visit(root, 0)
        if check_form(tuple(controls), tuple(fields)) != FORM_CANDIDATE:
            raise RuntimeError("FORM_OR_MODE_BLOCKED")
        buttons = [
            item
            for item in controls
            if item.name == "Paper Log In" and {"showing", "visible"} <= item.states
        ]
        if len(buttons) != 1:
            raise RuntimeError("LOGIN_BUTTON_AMBIGUOUS")
        yield vm, retained, "enabled" in buttons[0].states
    finally:
        for retained_ref in retained.values():
            api.release(vm, retained_ref)


def smoke(api, hwnd, verify, *, wait_seconds=10):
    """Вводить лише TEST_VALUES з SmokeJAB; очищає після спроби запису."""
    attempted = []

    def button_enabled():
        verify()
        with scan(api, hwnd) as (_, _, enabled):
            verify()
            return enabled

    def wait_button(expected):
        deadline = time.monotonic() + wait_seconds
        while True:
            if button_enabled() == expected:
                return True
            if time.monotonic() >= deadline:
                return False
            time.sleep(0.05)

    def write_field(name, *, clear=False):
        verify()
        with scan(api, hwnd) as (vm, refs, _):
            role = FIELD_ROLES[name]
            ref = refs[role]
            current_role, states = metadata(api.info(vm, ref))
            if current_role != role or not REQUIRED <= states:
                raise RuntimeError("FIELD_CHANGED")
            verify()
            if not clear:
                # Запис із невідомим результатом також потребує очищення.
                attempted.append(name)
            if not api.write_test(vm, ref, name, clear=clear):
                raise RuntimeError("FIELD_WRITE_FAILED")
            verify()
        print(f'{name.upper()}: {"CLEAR_OK" if clear else "SET_OK"}', flush=True)

    if button_enabled():
        raise RuntimeError("LOGIN_BUTTON_ALREADY_ENABLED")
    try:
        for field_name in FIELD_ROLES:
            write_field(field_name)
        if not wait_button(True):
            raise RuntimeError("LOGIN_BUTTON_NOT_ENABLED")
        print("PAPER_LOGIN_ENABLED=True", flush=True)
    finally:
        failed = False
        for field_name in reversed(attempted):
            try:
                write_field(field_name, clear=True)
            except (Exception, KeyboardInterrupt):
                failed = True
                print(f"{field_name.upper()}: CLEAR_UNCONFIRMED", flush=True)
        if failed:
            raise RuntimeError("MANUAL_CLEAR_REQUIRED")
        if attempted and not wait_button(False):
            raise RuntimeError("MANUAL_CLEAR_REQUIRED")
        if attempted:
            print("PAPER_LOGIN_DISABLED=True", flush=True)


def run():
    backend = WindowsBackend([PATH, GATEWAY, DEFAULT_LGE])
    target = jab.select_target(backend, PATH)
    guard = IdentityGuard(WindowsIdentityAPI(), "TWS", PATH, target.pid)
    verify_target(backend, guard, PATH)
    windows = target_windows(target.pid)
    if len(windows) != 1:
        raise RuntimeError("WINDOW_COUNT_INVALID")

    def verify():
        verify_target(backend, guard, PATH)
        if target_windows(target.pid) != windows:
            raise RuntimeError("WINDOW_CONTEXT_CHANGED")
        verify_target(backend, guard, PATH)

    previous_hash = jab.DLL_SHA256
    try:
        jab.DLL_SHA256 = TWS_DLL_SHA256
        api = SmokeJAB(Path(PATH).parent / "jre/bin/windowsaccessbridge-64.dll")
    finally:
        jab.DLL_SHA256 = previous_hash
    print("G06-29B TEST_ONLY; SYNTHETIC_ONLY; NO_SUBMIT", flush=True)
    print(f"PID={target.pid}; SESSION={target.session_id}", flush=True)
    smoke(api, windows[0], verify)
    verify()
    print("credential_value_reads=0 login_actions=0 broker_requests=0")
    print("G06-29B PASS; VISUAL_EMPTY_CHECK_REQUIRED")
    return 0


def main():
    parser = argparse.ArgumentParser(description="G06-29B TEST_ONLY, no login")
    parser.add_argument("--confirm-isolated-empty-paper", action="store_true")
    args = parser.parse_args()
    if not args.confirm_isolated_empty_paper:
        print("G06-29B BLOCKED; OPERATOR_CONFIRMATION_REQUIRED")
        return 2
    try:
        return run()
    except (Exception, KeyboardInterrupt) as exc:
        print(f"G06-29B BLOCKED; ERROR_TYPE={type(exc).__name__}")
        if isinstance(exc, RuntimeError) and str(exc) in {
            "FORM_OR_MODE_BLOCKED",
            "DUPLICATE_FIELD",
            "FIELD_CHANGED",
            "FIELD_WRITE_FAILED",
            "LOGIN_BUTTON_ALREADY_ENABLED",
            "LOGIN_BUTTON_NOT_ENABLED",
            "MANUAL_CLEAR_REQUIRED",
            "WINDOW_COUNT_INVALID",
            "WINDOW_CONTEXT_CHANGED",
            "JAB_DLL_HASH_MISMATCH",
            "TARGET_ABSENT_OR_AMBIGUOUS",
        }:
            print(str(exc))
        print("VISUAL_CHECK_REQUIRED; NO_LOGIN; NO_RETRY")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
