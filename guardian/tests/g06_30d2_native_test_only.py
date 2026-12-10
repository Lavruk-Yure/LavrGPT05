"""G06-30D2 TEST_ONLY. За замовчуванням лише пасивний preflight.

Активний режим: одна спроба Paper, окремий постійний test fence.
Не виконує API-запитів, не запускає/зупиняє TWS, не перемикає режим.
"""

import argparse
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path

from guardian.jab_protected_input import MAX_FIELD, transfer_field

PROFILE = "TWS"


def wipe(value):
    for index in range(len(value)):
        value[index] = 0


def read_secret(prompt):
    import msvcrt

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise RuntimeError("LOCAL_CONSOLE_REQUIRED")
    print(prompt, end="", flush=True)
    value = bytearray()
    complete = False
    try:
        while True:
            char = msvcrt.getwch()
            if char == "\r":
                if not value:
                    raise RuntimeError("EMPTY_INPUT")
                complete = True
                return value
            if char == "\b":
                if value:
                    value[-1] = 0
                    value.pop()
                continue
            if char in ("\x00", "\xe0"):
                msvcrt.getwch()
                raise RuntimeError("EXTENDED_KEY_BLOCKED")
            if not 32 <= ord(char) <= 126 or len(value) >= MAX_FIELD:
                raise RuntimeError("INPUT_NOT_SUPPORTED")
            value.append(ord(char))
    finally:
        if not complete:
            wipe(value)
        print(flush=True)


def transfer(store, fence, verify, set_text, vm, ref, field, *, clear=False):
    return transfer_field(
        store,
        fence,
        verify,
        set_text,
        vm,
        ref,
        field,
        profile=PROFILE,
        clear=clear,
    )


def run(active, counters):
    import guardian.java_access_bridge as jab
    from guardian import tws_ready_probe as ready
    from guardian.auth_fence import AuthFence
    from guardian.guardian_credentials import CredentialStore
    from guardian.jab_paper_auth import PaperJAB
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
        decode_metadata,
    )
    from guardian.tests.g06_29b_native_test_only import FIELD_ROLES, metadata, scan
    from guardian.tws_form import FORM_CANDIDATE, Control, check_form
    from guardian.tws_protected_submit import ProtectedSubmit
    from guardian.windows_backend import WindowsBackend

    backend = WindowsBackend([PATH, GATEWAY, DEFAULT_LGE])
    target = jab.select_target(backend, PATH)
    guard = IdentityGuard(WindowsIdentityAPI(), PROFILE, PATH, target.pid)

    def verify(expected=None):
        verify_target(backend, guard, PATH)
        current = frozenset(target_windows(target.pid))
        if expected is not None and current != expected:
            raise RuntimeError("WINDOW_CONTEXT_CHANGED")
        verify_target(backend, guard, PATH)
        return current

    initial = verify()
    if len(initial) != 1:
        raise RuntimeError("WINDOW_COUNT_INVALID")
    hwnd = next(iter(initial))

    def verify_form():
        verify(initial)

    class InputJAB(SmokeJAB):
        def transfer_field(
            self, credentials, auth_fence, vm, ref, field, *, clear=False
        ):
            self.pump()
            return transfer(
                credentials,
                auth_fence,
                verify_form,
                self._set_text,
                vm,
                ref,
                field,
                clear=clear,
            )

    dll = Path(PATH).parent / "jre/bin/windowsaccessbridge-64.dll"
    writer = InputJAB(dll, profile="TWS")
    reader = PaperJAB(dll, profile="TWS")

    @contextmanager
    def login_scan():
        """Зберігає лише посилання на унікальну кнопку Paper Log In."""
        verify_form()
        controls, fields, buttons = [], [], []
        nodes = 0
        vm, root = reader.root(hwnd)

        def visit(ref, node_route):
            nonlocal nodes
            keep = False
            try:
                nodes += 1
                if nodes > 4096 or len(node_route) > 40:
                    raise RuntimeError("TREE_LIMIT")
                info = reader.info(vm, ref)
                role, states = metadata(info)
                if role in BUTTON_ROLES:
                    name = decode_metadata(info.name)
                    controls.append(
                        Control(
                            name,
                            role,
                            frozenset(jab.STATES.intersection(states)),
                            bool(info.accessibleAction),
                        )
                    )
                    if name == "Paper Log In" and role == "push button":
                        node_actions = reader.actions(vm, ref)
                        buttons.append((node_route, node_actions, ref))
                        keep = True
                if "editable" in states and "showing" in states:
                    fields.append((role, REQUIRED <= states))
                if not 0 <= info.childrenCount <= 4096:
                    raise RuntimeError("CHILD_COUNT_INVALID")
                for index in range(info.childrenCount):
                    child = reader.child(vm, ref, index)
                    if not child:
                        raise RuntimeError("CHILD_UNAVAILABLE")
                    visit(child, (*node_route, index))
            finally:
                if not keep:
                    reader.release(vm, ref)

        try:
            visit(root, ())
            verify_form()
            if len(buttons) != 1:
                raise RuntimeError("LOGIN_BUTTON_AMBIGUOUS")
            route, actions, button_ref = buttons[0]
            form_snapshot = tuple(controls), tuple(fields), route, actions
            if check_form(*form_snapshot[:2]) != FORM_CANDIDATE:
                raise RuntimeError("FORM_OR_MODE_BLOCKED")
            yield vm, button_ref, form_snapshot
        finally:
            for _, _, retained_ref in buttons:
                reader.release(vm, retained_ref)

    def enabled():
        verify_form()
        with scan(writer, hwnd) as (_, _, state):
            verify_form()
            return state

    def wait_enabled(expected):
        enable_deadline = time.monotonic() + 10
        while time.monotonic() < enable_deadline:
            if enabled() == expected:
                return
            time.sleep(0.05)
        raise RuntimeError("LOGIN_BUTTON_STATE_TIMEOUT")

    # Відсутність активної кнопки не доводить порожність обох полів.
    with login_scan() as (_, _, snapshot):
        if snapshot[3] != ("click",):
            raise RuntimeError("LOGIN_ACTION_INVALID")
    if enabled():
        raise RuntimeError("LOGIN_BUTTON_ALREADY_ENABLED")
    folder = Path(os.environ["LOCALAPPDATA"]) / "LGEGuardian" / "TwsPaperAuthD2"
    if folder.exists():
        raise RuntimeError("D2_ALREADY_RESERVED_OPERATOR_REQUIRED")
    print(f"G06-30D2 TEST_ONLY; PID={target.pid}; PAPER_FORM=True")
    print("JAB_HASH_MATCH=True; PAPER_LOGIN_ENABLED=False", flush=True)
    if not active:
        print("PREFLIGHT_PASS; NO_CREDENTIALS; NO_SUBMIT")
        return 0

    # Оператор підтвердив порожню Paper-форму та ізоляцію, секрети локальні.
    with CredentialStore() as store:
        user, password = bytearray(), bytearray()
        try:
            user = read_secret("Paper Username (hidden): ")
            password = read_secret("Paper Password (hidden): ")
            store.put(PROFILE, user, password)
            if any(user) or any(password) or not store.has_credentials(PROFILE):
                raise RuntimeError("RAM_STORE_CONTRACT_FAILED")
        finally:
            wipe(user)
            wipe(password)
        verify_form()
        if enabled():
            raise RuntimeError("LOGIN_BUTTON_ALREADY_ENABLED")
        # Окреме одноразове сховище, не видаляється навіть після успіху.
        folder.mkdir(parents=True, exist_ok=False)
        fence = AuthFence(folder)
        fence.provision()
        with fence:
            model = ProtectedSubmit(fence)
            if not model.begin(True):
                raise RuntimeError("FENCE_ARM_BLOCKED")
            attempted = []
            snapshots = []

            def write_field(field, *, clear=False):
                verify_form()
                with scan(writer, hwnd) as (vm, field_refs, _):
                    role = FIELD_ROLES[field]
                    ref = field_refs[role]
                    current_role, states = metadata(writer.info(vm, ref))
                    if current_role != role or not REQUIRED <= states:
                        raise RuntimeError("FIELD_CHANGED")
                    verify_form()
                    if not clear:
                        attempted.append(field)
                    if not writer.transfer_field(
                        store,
                        fence,
                        vm,
                        ref,
                        field,
                        clear=clear,
                    ):
                        raise RuntimeError("FIELD_WRITE_FAILED")
                    verify_form()

            def observe():
                with login_scan() as (_, _, current):
                    snapshots.append(current)
                    return current

            def click(route):
                with login_scan() as (vm, ref, current):
                    if current != snapshots[-1] or current[2] != route:
                        raise RuntimeError("LOGIN_BUTTON_CHANGED")
                    info = reader.info(vm, ref)
                    role, states = metadata(info)
                    if (
                        role != "push button"
                        or not info.accessibleAction
                        or decode_metadata(info.name) != "Paper Log In"
                        or not {"enabled", "showing", "visible"} <= states
                        or reader.actions(vm, ref) != ("click",)
                    ):
                        raise RuntimeError("LOGIN_BUTTON_CHANGED")
                    verify_form()
                    if not fence.pending() or counters["login"]:
                        raise RuntimeError("SUBMIT_BLOCKED")
                    counters["login"] += 1
                    print("PAPER_LOGIN_ATTEMPTED=1", flush=True)
                    return bool(reader.click(vm, ref))

            try:
                for field_name in FIELD_ROLES:
                    write_field(field_name)
                wait_enabled(True)
                if not model.confirm_input(True):
                    raise RuntimeError("INPUT_CONFIRMATION_BLOCKED")
                # Після введення секрети більше не потрібні Guardian.
                store.clear(PROFILE)
                if store.has_credentials(PROFILE):
                    raise RuntimeError("RAM_CLEAR_FAILED")
                print("RAM_STORE_CLEARED=True", flush=True)
                if not model.submit(verify_form, observe, click):
                    raise RuntimeError("PROTECTED_SUBMIT_BLOCKED")
                if model.submit(verify_form, observe, click):
                    raise RuntimeError("REPEAT_CONTRACT_FAILED")
            finally:
                if not counters["login"]:
                    # До Submit очищаємо лише підтверджену початкову форму.
                    failed = False
                    for field_name in reversed(attempted):
                        try:
                            write_field(field_name, clear=True)
                        except (Exception, KeyboardInterrupt):
                            failed = True
                    if failed:
                        raise RuntimeError("MANUAL_CLEAR_REQUIRED")
                    if attempted:
                        wait_enabled(False)
                if store.has_credentials(PROFILE):
                    store.clear(PROFILE)

            # Після Submit жодного повторного введення або Login.
            deadline = time.monotonic() + 120
            while time.monotonic() < deadline:
                windows = verify()
                if len(windows) > 1:
                    raise RuntimeError("OPERATOR_REQUIRED_WINDOW_CHANGE")
                if len(windows) == 1:
                    current_hwnd = next(iter(windows))
                    with ready.scan(reader, current_hwnd, "data") as result:
                        _, refs, markers, _ = result
                        if ready.authenticated(markers) and len(refs) == 1:
                            verify(windows)
                            break
                time.sleep(0.5)
            else:
                raise RuntimeError("AUTHENTICATED_UI_TIMEOUT")
            status = ready.probe(reader, verify, counters)
            print(f"PRIMARY_STATUS={status.upper()}")
            if status != "connected":
                raise RuntimeError("PRIMARY_NOT_CONNECTED")
            fence.resolve_ready()
            if fence.pending():
                raise RuntimeError("FENCE_CLEAR_FAILED")
            print("READY=True; API_HANDSHAKE=False; FENCE_PENDING=False")
    print("G06-30D2 PASS")
    return 0


def main():
    parser = argparse.ArgumentParser(description="G06-30D2 TEST_ONLY")
    parser.add_argument("--confirm-isolated-empty-paper-login", action="store_true")
    args = parser.parse_args()
    counters = {"login": 0, "data": 0, "close": 0}
    try:
        if os.name != "nt":
            raise RuntimeError("WINDOWS_REQUIRED")
        return run(args.confirm_isolated_empty_paper_login, counters)
    except (Exception, KeyboardInterrupt) as exc:
        # Не друкуємо traceback або повідомлення, що можуть містити секрети.
        print(f"G06-30D2 BLOCKED; ERROR_TYPE={type(exc).__name__}")
        print("CHECK_UI_MANUALLY; NO_RETRY; READY=UNKNOWN")
        return 2
    finally:
        print(f'login_actions={counters["login"]} broker_requests=0')
        print(f'DATA={counters["data"]}; CLOSE={counters["close"]}')


if __name__ == "__main__":
    raise SystemExit(main())
