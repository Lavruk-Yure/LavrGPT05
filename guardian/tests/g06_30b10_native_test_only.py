"""G06-30B10 TEST_ONLY: цикл Connections без авторизації та API."""

import argparse
import os
import time
from contextlib import contextmanager
from pathlib import Path

import guardian.java_access_bridge as jab
from guardian.jab_paper_auth import PaperJAB
from guardian.jab_ready_probe import target_windows
from guardian.native_recovery import verify_target
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.tests.g06_28_native_test_only import (
    GATEWAY,
    PATH,
    TWS_DLL_SHA256,
    decode_metadata,
)
from guardian.windows_backend import WindowsBackend

MARKERS = frozenset({"simulated trading", "mosaic", "new window", "paper log in"})
BUTTON_STATES = frozenset({"enabled", "showing", "visible"})


def authenticated(markers):
    return MARKERS - {"paper log in"} <= markers and "paper log in" not in markers


def primary_status(labels):
    primary = [route for route, name in labels if name == "primary"]
    if len(primary) != 1 or not primary[0]:
        raise RuntimeError("PRIMARY_AMBIGUOUS")
    row = primary[0][:-1]
    statuses = [
        name
        for route, name in labels
        if route[: len(row)] == row
        and len(route) > len(row)
        and route[len(row)] != primary[0][-1]
        and name in {"connected", "disconnected"}
    ]
    if len(statuses) != 1:
        raise RuntimeError("PRIMARY_STATUS_AMBIGUOUS")
    return statuses[0]


def meta(info):
    role = decode_metadata(info.role_en_US)
    states = frozenset(
        part.strip() for part in decode_metadata(info.states_en_US).split(",")
    )
    return role, states


def is_dialog(info):
    return (
        decode_metadata(info.role_en_US) == "dialog"
        and decode_metadata(info.name).strip().casefold() == "connections"
    )


def button_matches(info, kind):
    role, states = meta(info)
    if (
        role != "push button"
        or not BUTTON_STATES <= states
        or not info.accessibleAction
    ):
        return False
    name = decode_metadata(info.name).strip().casefold()
    if kind == "close":
        return name == "close"
    if kind != "data":
        return False
    description = decode_metadata(info.description).casefold()
    return (
        name == "data"
        or "market data connectivity status" in name
        or "market data connectivity status" in description
    )


@contextmanager
def scan(api, hwnd, kind):
    """Читає метадані; зберігає лише посилання на цільову кнопку."""
    markers = set()
    labels = []
    retained = []
    count = 0
    root_vm, root = api.root(hwnd)

    def visit(ref, route):
        nonlocal count
        keep = False
        try:
            count += 1
            if count > 20000 or len(route) > 60:
                raise RuntimeError("TREE_LIMIT")
            info = api.info(root_vm, ref)
            role, states = meta(info)
            if not route and kind == "close" and not is_dialog(info):
                raise RuntimeError("DIALOG_CHANGED")
            if "showing" in states and "editable" not in states:
                if role not in {"password text", "text"}:
                    name = decode_metadata(info.name).strip().casefold()
                    markers.update(marker for marker in MARKERS if marker in name)
                    if role == "label" and name in {
                        "primary",
                        "connected",
                        "disconnected",
                    }:
                        labels.append((route, name))
            if button_matches(info, kind):
                retained.append(ref)
                keep = True
            if not 0 <= info.childrenCount <= 20000:
                raise RuntimeError("CHILD_COUNT_INVALID")
            for index in range(info.childrenCount):
                child = api.child(root_vm, ref, index)
                if not child:
                    raise RuntimeError("CHILD_UNAVAILABLE")
                visit(child, (*route, index))
        finally:
            if not keep:
                api.release(root_vm, ref)

    try:
        visit(root, ())
        yield root_vm, tuple(retained), frozenset(markers), tuple(labels)
    finally:
        for retained_ref in retained:
            api.release(root_vm, retained_ref)


def click_checked(api, vm, refs, kind, verify, expected, counters):
    if len(refs) != 1:
        raise RuntimeError("BUTTON_AMBIGUOUS")
    verify(expected)
    ref = refs[0]
    if not button_matches(api.info(vm, ref), kind):
        raise RuntimeError("BUTTON_CHANGED")
    if api.actions(vm, ref) != ("click",):
        raise RuntimeError("ACTION_INVALID")
    verify(expected)
    if counters[kind]:
        raise RuntimeError("REPEAT_BLOCKED")
    counters[kind] += 1
    print(f"{kind.upper()}_CLICK_ATTEMPTED", flush=True)
    if not api.click(vm, ref):
        raise RuntimeError("CLICK_OUTCOME_UNKNOWN")


def wait_windows(verify, previous, expected=None):
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        current = verify()
        if expected is None:
            if len(current) == 2 and previous < current:
                return current
        elif current == expected:
            return current
        if current != previous:
            raise RuntimeError("UNEXPECTED_WINDOW_CHANGE")
        time.sleep(0.1)
    raise RuntimeError("WINDOW_TIMEOUT")


def probe(api, verify, counters):
    initial = verify()
    if len(initial) != 1:
        raise RuntimeError("INITIAL_WINDOW_COUNT_INVALID")
    main_hwnd = next(iter(initial))
    with scan(api, main_hwnd, "data") as (vm, refs, markers, _labels):
        if not authenticated(markers):
            raise RuntimeError("AUTHENTICATED_UI_REQUIRED")
        click_checked(api, vm, refs, "data", verify, initial, counters)
    opened = wait_windows(verify, initial)
    dialog_hwnd = next(iter(opened - initial))
    # Закриваємо лише діалог, відкритий цим тестом, після перевірки його типу.
    with scan(api, dialog_hwnd, "close") as (vm, refs, _markers, labels):
        status = primary_status(labels)
        click_checked(api, vm, refs, "close", verify, opened, counters)
    wait_windows(verify, opened, initial)
    with scan(api, main_hwnd, "data") as (_vm, refs, markers, _labels):
        if not authenticated(markers) or len(refs) != 1:
            raise RuntimeError("AUTHENTICATED_UI_CHANGED")
    verify(initial)
    return status


def run(counters):
    backend = WindowsBackend([PATH, GATEWAY])
    target = jab.select_target(backend, PATH)
    guard = IdentityGuard(WindowsIdentityAPI(), "TWS", PATH, target.pid)

    def verify(expected=None):
        verify_target(backend, guard, PATH)
        current = frozenset(target_windows(target.pid))
        if expected is not None and current != expected:
            raise RuntimeError("WINDOW_CONTEXT_CHANGED")
        verify_target(backend, guard, PATH)
        return current

    old_hash = jab.DLL_SHA256
    try:
        jab.DLL_SHA256 = TWS_DLL_SHA256
        api = PaperJAB(Path(PATH).parent / "jre/bin/windowsaccessbridge-64.dll")
    finally:
        jab.DLL_SHA256 = old_hash
    print(f"G06-30B10 TEST_ONLY; PID={target.pid}", flush=True)
    status = probe(api, verify, counters)
    print("AUTHENTICATED_UI=True; CONNECTIONS_CLOSED=True; MAIN_WINDOW_RETAINED=True")
    print(f"PRIMARY_STATUS={status.upper()}")
    ready = status == "connected"
    print(f"READY={ready}; API_HANDSHAKE=False")
    print("G06-30B10 PASS" if ready else "G06-30B10 BLOCKED")
    return 0 if ready else 2


def main():
    parser = argparse.ArgumentParser(description="G06-30B10 TEST_ONLY; no login")
    parser.add_argument("--confirm-isolated-paper-observation", action="store_true")
    args = parser.parse_args()
    if os.name != "nt" or not args.confirm_isolated_paper_observation:
        print("G06-30B10 BLOCKED; WINDOWS_AND_CONFIRMATION_REQUIRED")
        return 2
    counters = {"data": 0, "close": 0}
    try:
        return run(counters)
    except (Exception, KeyboardInterrupt) as exc:
        print(f"G06-30B10 BLOCKED; ERROR_TYPE={type(exc).__name__}; READY=UNKNOWN")
        print("CHECK_UI_MANUALLY; NO_RETRY")
        return 2
    finally:
        print(
            f'DATA_CLICK_ATTEMPTS={counters["data"]};'
            f' CLOSE_CLICK_ATTEMPTS={counters["close"]}'
        )
        print("login_actions=0 broker_requests=0")


if __name__ == "__main__":
    raise SystemExit(main())
