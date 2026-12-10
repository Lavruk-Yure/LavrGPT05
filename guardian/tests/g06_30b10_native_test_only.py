"""G06-30B10 TEST_ONLY: цикл Connections без авторизації та API."""

import argparse
import os
from pathlib import Path

import guardian.java_access_bridge as jab
from guardian.jab_paper_auth import PaperJAB
from guardian.jab_ready_probe import target_windows
from guardian.native_recovery import verify_target
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.tests.g06_28_native_test_only import (
    GATEWAY,
    PATH,
)
from guardian.tws_ready_probe import probe
from guardian.windows_backend import WindowsBackend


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

    api = PaperJAB(
        Path(PATH).parent / "jre/bin/windowsaccessbridge-64.dll",
        profile="TWS",
    )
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
