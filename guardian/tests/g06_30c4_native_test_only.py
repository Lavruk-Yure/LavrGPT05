"""G06-30C4 TEST_ONLY: синтетичне введення та нативні метадані Submit.

Натискання Login відсутнє. Тимчасовий AuthFence; лише фіксовані fixtures.
"""

import argparse
import os
import tempfile
import time
from pathlib import Path


def run():
    import guardian.java_access_bridge as jab
    from guardian.auth_fence import AuthFence
    from guardian.guardian_credentials import CredentialStore
    from guardian.jab_paper_auth import PaperJAB
    from guardian.jab_ready_probe import target_windows
    from guardian.jab_text_smoke import TEST_VALUES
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
    from guardian.tests.g06_29d2_native_test_only import TransferSmokeJAB
    from guardian.tws_protected_submit import ProtectedSubmit
    from guardian.tws_form import Control
    from guardian.windows_backend import WindowsBackend

    class ObservationJAB(PaperJAB):
        """Забороняє натискання навіть при помилковому виклику."""

        def click(self, vm, ref):
            raise RuntimeError("NATIVE_CLICK_FORBIDDEN")

    backend = WindowsBackend([PATH, GATEWAY, DEFAULT_LGE])
    target = jab.select_target(backend, PATH)
    guard = IdentityGuard(WindowsIdentityAPI(), "TWS", PATH, target.pid)
    verify_target(backend, guard, PATH)
    windows = target_windows(target.pid)
    if len(windows) != 1:
        raise RuntimeError("WINDOW_COUNT_INVALID")
    hwnd = windows[0]

    def verify():
        verify_target(backend, guard, PATH)
        if target_windows(target.pid) != windows:
            raise RuntimeError("WINDOW_CONTEXT_CHANGED")
        verify_target(backend, guard, PATH)

    print(
        f"G06-30C4 TEST_ONLY; PID={target.pid}; SYNTHETIC_ONLY; FENCE=TEMP_ONLY",
        flush=True,
    )
    with tempfile.TemporaryDirectory(prefix="lge-g06-30c4-") as directory:
        folder = Path(directory)
        fence = AuthFence(folder)
        fence.provision()
        with fence, CredentialStore() as store:
            user = bytearray(TEST_VALUES["Username"], "utf-8")
            password = bytearray(TEST_VALUES["Password"], "utf-8")
            store.put("TWS", user, password)
            if any(user) or any(password) or not store.has_credentials("TWS"):
                raise RuntimeError("RAM_FIXTURE_CONTRACT_FAILED")
            dll = Path(PATH).parent / "jre/bin/windowsaccessbridge-64.dll"
            writer = TransferSmokeJAB(dll, store, fence, verify)
            reader = ObservationJAB(dll, profile="TWS")

            reads = 0
            mock_actions = 0
            attempted = []
            model = ProtectedSubmit(fence)

            def enabled():
                verify()
                with scan(writer, hwnd) as (_, _, state):
                    verify()
                    return state

            def wait_enabled(expected):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    if enabled() == expected:
                        return
                    time.sleep(0.05)
                raise RuntimeError("LOGIN_BUTTON_STATE_TIMEOUT")

            def write_field(field_name, *, clear=False):
                verify()
                with scan(writer, hwnd) as (vm, refs, _):
                    role = FIELD_ROLES[field_name]
                    ref = refs[role]
                    current_role, states = metadata(writer.info(vm, ref))
                    if current_role != role or not REQUIRED <= states:
                        raise RuntimeError("FIELD_CHANGED")
                    verify()
                    if not clear:
                        attempted.append(field_name)
                    if not writer.write_test(vm, ref, field_name, clear=clear):
                        raise RuntimeError("FIELD_WRITE_FAILED")
                    verify()
                print(
                    f'{field_name.upper()}: {"CLEAR_OK" if clear else "SET_OK"}',
                    flush=True,
                )

            def observe():
                nonlocal reads
                verify()
                controls, fields, buttons = [], [], []
                nodes = 0
                vm, root = reader.root(hwnd)

                def visit(ref, node_route):
                    nonlocal nodes
                    try:
                        nodes += 1
                        if nodes > 4096 or len(node_route) > 40:
                            raise RuntimeError("TREE_LIMIT")
                        info = reader.info(vm, ref)
                        role, states = metadata(info)
                        if role in BUTTON_ROLES:
                            button_name = decode_metadata(info.name)
                            control = Control(
                                button_name,
                                role,
                                frozenset(jab.STATES.intersection(states)),
                                bool(info.accessibleAction),
                            )
                            controls.append(control)
                            if button_name == "Paper Log In" and role == "push button":
                                buttons.append((node_route, reader.actions(vm, ref)))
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
                        reader.release(vm, ref)

                visit(root, ())
                verify()
                reads += 1
                print(f"FORM_READ={reads}; NODES={nodes}", flush=True)
                if len(buttons) != 1:
                    raise RuntimeError("LOGIN_BUTTON_AMBIGUOUS")
                route, actions = buttons[0]
                return tuple(controls), tuple(fields), route, actions

            def mock_click(_route):
                nonlocal mock_actions
                verify()
                if not fence.pending() or mock_actions:
                    raise RuntimeError("MOCK_ACTION_BLOCKED")
                mock_actions += 1
                print("MOCK_SUBMIT=1; NATIVE_CLICK=False", flush=True)
                return True

            if enabled():
                raise RuntimeError("LOGIN_BUTTON_ALREADY_ENABLED")
            verify()
            if not model.begin(True):
                raise RuntimeError("FENCE_ARM_BLOCKED")
            try:
                for name in FIELD_ROLES:
                    write_field(name)
                wait_enabled(True)
                print("PAPER_LOGIN_ENABLED=True", flush=True)
                if not model.confirm_input(True):
                    raise RuntimeError("INPUT_CONFIRMATION_BLOCKED")
                if not model.submit(verify, observe, mock_click):
                    raise RuntimeError("PROTECTED_SUBMIT_BLOCKED")
                if (
                    model.submit(verify, observe, mock_click)
                    or reads != 2
                    or mock_actions != 1
                ):
                    raise RuntimeError("REPEAT_CONTRACT_FAILED")
                print("FORM_RECHECKS=2; REPEAT_BLOCKED=True", flush=True)
            finally:
                failed = False
                for name in reversed(attempted):
                    try:
                        write_field(name, clear=True)
                    except (Exception, KeyboardInterrupt):
                        failed = True
                if failed:
                    raise RuntimeError("MANUAL_CLEAR_REQUIRED")
                wait_enabled(False)
                print("PAPER_LOGIN_DISABLED=True", flush=True)
                store.clear("TWS")
                if store.has_credentials("TWS"):
                    raise RuntimeError("RAM_CLEAR_FAILED")
                print("RAM_ONLY_FIXTURES_CLEARED=True", flush=True)
            if not fence.pending():
                raise RuntimeError("FENCE_PENDING_REQUIRED")
        with AuthFence(folder) as reopened:
            if not reopened.pending() or ProtectedSubmit(reopened).begin(True):
                raise RuntimeError("PENDING_NOT_PERSISTED")
        print("TEMP_FENCE_PENDING=True; REOPEN_PENDING=True")
    print("G06-30C4 PASS; VISUAL_EMPTY_CHECK_REQUIRED")
    return 0


def main():
    parser = argparse.ArgumentParser(description="G06-30C4 TEST_ONLY, no login")
    parser.add_argument("--confirm-isolated-empty-paper", action="store_true")
    args = parser.parse_args()
    if os.name != "nt" or not args.confirm_isolated_empty_paper:
        print("G06-30C4 BLOCKED; WINDOWS_AND_CONFIRMATION_REQUIRED")
        return 2
    try:
        return run()
    except (Exception, KeyboardInterrupt) as exc:
        print(f"G06-30C4 BLOCKED; ERROR_TYPE={type(exc).__name__}")
        print("VISUAL_CHECK_REQUIRED; NO_LOGIN; NO_RETRY")
        return 2
    finally:
        print("login_actions=0 broker_requests=0")


if __name__ == "__main__":
    raise SystemExit(main())
