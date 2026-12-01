"""G05-17: пасивна діагностика авторизованого вікна Gateway."""

import argparse
import ctypes as c
import os
import subprocess
import sys
from collections.abc import Callable
from ctypes import wintypes as w
from pathlib import Path
from typing import cast

from guardian.java_access_bridge import (
    ERROR_CODES, NativeJAB, _bind, _decode, select_target,
)
from guardian.LGE_Guardian import DEFAULT_GATEWAY, resolve_profiles
from guardian.process_monitor import current_session_id
from guardian.windows_backend import WindowsBackend

LABELS = frozenset({
    "connection status", "purpose", "status", "interactive brokers api server",
    "market data farm", "historical data farm", "connected", "disconnected",
    "connecting", "on", "off", "inactive", "ibkr gateway", "paper log in",
    "live log in", "username", "password", "simulated trading",
})
ROLES = frozenset({
    "frame", "dialog", "window", "panel", "label", "table", "row header",
    "column header", "text", "password text", "list", "list item",
    "push button", "toggle button", "status bar", "unknown",
})
PORT_STATES = frozenset({"NOT_LISTENING", "LISTENING_OWNED", "LISTENER_CONFLICT"})


def safe_label(value):
    normalized = value.strip().casefold()
    if normalized in LABELS:
        return normalized
    for prefix in ("on:", "off:", "inactive:"):
        if normalized.startswith(prefix):
            return prefix + " [redacted]"
    return None


def probe_tree(api, vm, root, *, max_nodes=4096, max_depth=40):
    """Only allowlisted metadata; no text/value, actions or raw descriptions."""
    hits = []
    count = 0

    def visit(ref, path):
        nonlocal count
        try:
            count += 1
            if count > max_nodes or len(path) > max_depth:
                raise RuntimeError("TREE_LIMIT")
            info = api.info(vm, ref)
            if not 0 <= info.childrenCount <= max_nodes:
                raise RuntimeError("CHILD_COUNT_INVALID")
            role = _decode(info.role_en_US)
            role = role if role in ROLES else "other"
            name = safe_label(_decode(info.name))
            desc = safe_label(_decode(info.description))
            table = bool(info.accessibleInterfaces & 16) or role == "table"
            if name or desc or table or role in ("frame", "dialog", "window"):
                states = set(_decode(info.states_en_US).split(","))
                hits.append((path, role, name, desc, table, "showing" in states))
            for idx in range(info.childrenCount):
                child = api.child(vm, ref, idx)
                if not child:
                    raise RuntimeError("CHILD_UNAVAILABLE")
                visit(child, (*path, idx))
        finally:
            api.release(vm, ref)

    if not root:
        raise RuntimeError("ROOT_UNAVAILABLE")
    visit(root, ())
    return count, hits


def target_windows(pid):
    user = c.WinDLL("user32", use_last_error=True)
    callback_type = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    get_pid = _bind(
        user, "GetWindowThreadProcessId", w.DWORD, w.HWND, c.POINTER(w.DWORD)
    )
    visible = _bind(user, "IsWindowVisible", w.BOOL, w.HWND)
    enum = _bind(user, "EnumWindows", w.BOOL, callback_type, w.LPARAM)
    matches = []

    def callback(hwnd, _param):
        owner = w.DWORD()
        if get_pid(hwnd, c.byref(owner)) and owner.value == pid and visible(hwnd):
            matches.append(hwnd)
        return True

    make_callback = cast(
        Callable[[Callable[..., bool]], object], cast(object, callback_type)
    )
    enum_callback = make_callback(callback)
    if not enum(enum_callback, 0) or not 1 <= len(matches) <= 8:
        raise RuntimeError("WINDOW_COUNT_INVALID")
    return tuple(sorted(matches))


def port_snapshot(backend, pid):
    result = tuple(backend.listener_status(port, pid) for port in (4001, 4002))
    if any(status not in PORT_STATES for status in result):
        raise RuntimeError("PORT_STATUS_UNKNOWN")
    return result


def worker(args):
    profiles, _ = resolve_profiles(args.config, {"IB_GATEWAY": args.gateway})
    path = profiles["IB_GATEWAY"] or DEFAULT_GATEWAY
    backend = WindowsBackend([path])
    target = select_target(backend, path)
    windows = target_windows(target.pid)

    def verify():
        if (select_target(backend, path) != target
                or current_session_id() != target.session_id
                or target_windows(target.pid) != windows):
            raise RuntimeError("TARGET_CHANGED")

    verify()
    before = port_snapshot(backend, target.pid)
    dll = Path(path).parent / "jre" / "bin" / "windowsaccessbridge-64.dll"
    api = NativeJAB(dll)
    results = []
    for hwnd in windows:
        verify()
        try:
            vm, root = api.root(hwnd)
        except RuntimeError as exc:
            if str(exc) != "JAB_ROOT_TIMEOUT":
                raise
            results.append(None)
            continue
        results.append(probe_tree(api, vm, root))
    verify()
    after = port_snapshot(backend, target.pid)
    print("G05-17 READ_ONLY; READY_NOT_EVALUATED")
    print(f"PID={target.pid} SESSION={target.session_id}")
    for index, result in enumerate(results):
        if result is None:
            print(f"window={index} JAB_ROOT_UNAVAILABLE")
            continue
        count, hits = result
        print(f"window={index} nodes={count} matches={len(hits)}")
        for node_path, role, name, desc, table, showing in hits:
            print(f"  path={node_path} role={role} name={name} desc={desc} "
                  f"table={table} showing={showing}")
    print(f"4001={after[0]} 4002={after[1]} ports_stable={before == after}")
    print("input_actions=0 credential_value_reads=0 broker_requests=0")
    return 0 if any(result is not None for result in results) else 2


def main():
    parser = argparse.ArgumentParser(description="G05-17 READ_ONLY status probe")
    parser.add_argument("--config")
    parser.add_argument("--gateway")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.name != "nt":
        print("G05-17 BLOCKED: WINDOWS_REQUIRED")
        return 2
    if args.worker:
        try:
            return worker(args)
        except (Exception, KeyboardInterrupt) as exc:
            print(f"G05-17 BLOCKED: {type(exc).__name__}")
            if isinstance(exc, RuntimeError) and str(exc) in ERROR_CODES | {
                "WINDOW_COUNT_INVALID", "PORT_STATUS_UNKNOWN",
            }:
                print(str(exc))
            return 2
    try:
        return subprocess.run(
            [sys.executable, "-m", "guardian.jab_ready_probe", *sys.argv[1:],
             "--worker"], timeout=60, check=False,
        ).returncode
    except (subprocess.TimeoutExpired, KeyboardInterrupt, OSError):
        print("G05-17 INTERRUPTED; READY_NOT_EVALUATED")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
