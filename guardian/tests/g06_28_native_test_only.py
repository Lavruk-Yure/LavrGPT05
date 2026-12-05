"""G06-28 TEST_ONLY: нативні метадані TWS, тимчасовий AuthFence.

Умовна дія — лише лічильник. Немає введення, submit або READY.
"""

import argparse
import tempfile
from pathlib import Path

import guardian.java_access_bridge as jab
from guardian.auth_fence import AuthFence
from guardian.jab_ready_probe import target_windows
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.tests.test_g06_27 import GATEWAY, PATH, rechecked_mock_attempt
from guardian.tws_form import Control
from guardian.windows_backend import WindowsBackend

TWS_DLL_SHA256 = "e8095e75de0fcd53eacc55c302b37f391cd43522eb5f8876e038d72a8caf5ed5"
REQUIRED = frozenset({"editable", "enabled", "focusable", "showing", "visible"})
BUTTON_ROLES = frozenset({"toggle button", "push button", "check box"})


def decode_metadata(buf):
    """Декодує метадані JAB без читання значень полів."""
    return bytes(buf).decode("utf-16-le", errors="replace").split("\0", 1)[0]


def read_form(api, hwnd):
    """Повторює прийнятий обхід G06-22: лише метадані, без значень полів."""
    controls = []
    fields = []
    count = 0

    def visit(vm, ref, depth):
        nonlocal count
        try:
            count += 1
            if count > 4096 or depth > 40:
                raise RuntimeError("TREE_LIMIT")
            info = api.info(vm, ref)
            role = decode_metadata(info.role_en_US)
            states = frozenset(
                state.strip() for state in decode_metadata(info.states_en_US).split(",")
            )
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
                fields.append((role, REQUIRED.issubset(states)))
            if not 0 <= info.childrenCount <= 4096:
                raise RuntimeError("CHILD_COUNT_INVALID")
            for index in range(info.childrenCount):
                child = api.child(vm, ref, index)
                if not child:
                    raise RuntimeError("CHILD_UNAVAILABLE")
                visit(vm, child, depth + 1)
        finally:
            api.release(vm, ref)

    root_vm, root = api.root(hwnd)
    visit(root_vm, root, 0)
    return tuple(controls), tuple(fields), count


def run():
    backend = WindowsBackend([PATH, GATEWAY])
    target = jab.select_target(backend, PATH)
    guard = IdentityGuard(WindowsIdentityAPI(), "TWS", PATH, target.pid)
    # Заміна дозволеного хешу лише на час цього діагностичного процесу.
    previous_hash = jab.DLL_SHA256
    try:
        jab.DLL_SHA256 = TWS_DLL_SHA256
        api = jab.NativeJAB(Path(PATH).parent / "jre/bin/windowsaccessbridge-64.dll")
    finally:
        jab.DLL_SHA256 = previous_hash

    reads = []
    actions = 0
    print("G06-28 TEST_ONLY; PROFILE=TWS; FENCE=TEMP_ONLY", flush=True)
    print(f"PID={target.pid}; SESSION={target.session_id}", flush=True)
    with tempfile.TemporaryDirectory(prefix="lge-g06-28-") as directory:
        folder = Path(directory)
        fence = AuthFence(folder)
        fence.provision()

        def observe(hwnd):
            controls, fields, nodes = read_form(api, hwnd)
            reads.append(nodes)
            print(f"FORM_READ={len(reads)}; NODES={nodes}", flush=True)
            return controls, fields

        def model_action():
            nonlocal actions
            if not fence.pending():
                raise RuntimeError("FENCE_PENDING_REQUIRED")
            actions += 1

        with fence:
            if fence.pending():
                raise RuntimeError("TEMP_FENCE_NOT_CLEAR")
            if not rechecked_mock_attempt(
                fence,
                backend,
                guard,
                target_windows,
                observe,
                True,
                model_action,
            ):
                raise RuntimeError("FORM_OR_MODE_BLOCKED")
            if not fence.pending() or len(reads) != 2 or actions != 1:
                raise RuntimeError("NATIVE_GATE_CONTRACT_FAILED")
            if rechecked_mock_attempt(
                fence,
                backend,
                guard,
                target_windows,
                observe,
                True,
                model_action,
            ):
                raise RuntimeError("REPEAT_NOT_BLOCKED")
            if len(reads) != 2 or actions != 1 or not fence.pending():
                raise RuntimeError("REPEAT_CONTRACT_FAILED")
        with AuthFence(folder) as reopened:
            if not reopened.pending():
                raise RuntimeError("PENDING_NOT_PERSISTED")

        print("FORM_RECHECKS=2; MOCK_ACTIONS=1; REPEAT_BLOCKED=True")
        print("TEMP_FENCE_PENDING=True; REOPEN_PENDING=True")
        # READY не імітуємо; тимчасовий каталог видаляється після виходу.
    print("AUTHORIZATION_ALLOWED=False")
    print("input_actions=0 credential_value_reads=0 broker_requests=0")
    print("G06-28 PASS")
    return 0


def main():
    parser = argparse.ArgumentParser(description="G06-28 TEST_ONLY native safety gate")
    parser.add_argument("--confirm-paper-observation", action="store_true")
    args = parser.parse_args()
    if not args.confirm_paper_observation:
        print("G06-28 BLOCKED; OPERATOR_CONFIRMATION_REQUIRED")
        return 2
    try:
        return run()
    except (Exception, KeyboardInterrupt) as exc:
        print(f"G06-28 BLOCKED; ERROR_TYPE={type(exc).__name__}")
        if isinstance(exc, RuntimeError) and str(exc) in {
            "TARGET_ABSENT_OR_AMBIGUOUS",
            "TARGET_IDENTITY_MISMATCH",
            "IDENTITY_CHANGED",
            "FOREIGN_USER",
            "FOREIGN_SESSION",
            "JAB_DLL_HASH_MISMATCH",
            "JAB_ROOT_TIMEOUT",
            "CONTEXT_INFO_FAILED",
            "WINDOW_COUNT_INVALID",
            "WINDOW_CONTEXT_CHANGED",
            "FORM_OR_MODE_BLOCKED",
            "TREE_LIMIT",
            "CHILD_COUNT_INVALID",
            "CHILD_UNAVAILABLE",
            "TEMP_FENCE_NOT_CLEAR",
            "FENCE_PENDING_REQUIRED",
            "NATIVE_GATE_CONTRACT_FAILED",
            "REPEAT_NOT_BLOCKED",
            "REPEAT_CONTRACT_FAILED",
            "PENDING_NOT_PERSISTED",
        }:
            print(str(exc))
        print("AUTHORIZATION_ALLOWED=False; input_actions=0 broker_requests=0")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
