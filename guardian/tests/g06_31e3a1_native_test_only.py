"""G06-31E3A1: реальний TWS observation worker без авторизації."""

import argparse
import os
import tempfile
from pathlib import Path

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import Observation
from guardian.java_access_bridge import select_target
from guardian.native_recovery import verify_target
from guardian.tests.g06_28_native_test_only import GATEWAY, PATH
from guardian.tws_native_recovery import NativeTwsRecoveryAdapter
from guardian.windows_backend import WindowsBackend


def run(expected):
    backend = WindowsBackend([PATH, GATEWAY])
    target = select_target(backend, PATH)
    with tempfile.TemporaryDirectory(prefix="lge-g06-31e3a1-") as directory:
        fence = AuthFence(Path(directory))
        fence.provision()
        with fence:
            adapter = NativeTwsRecoveryAdapter(backend, PATH, fence)
            guard = adapter.bind(target.pid)
            if fence.pending() or adapter.launched_here(guard):
                raise RuntimeError("INITIAL_CONTEXT_INVALID")
            print("G06-31E3A1 TEST_ONLY; PROFILE=TWS; FENCE=TEMP_ONLY", flush=True)
            print(f"PID={target.pid}; SESSION={target.session_id}", flush=True)
            observation = adapter.observe(guard)
            verify_target(backend, guard, PATH)
            pending = fence.pending()
            owned = adapter.launched_here(guard)
            print(f"OBSERVATION={observation.value}; EXPECTED={expected.value}")
            print(f"FENCE_PENDING={pending}; LAUNCHED_HERE={owned}")
            if observation != expected or pending or owned:
                raise RuntimeError("OBSERVATION_OR_CONTEXT_MISMATCH")
            print("WORKER_PROTOCOL=PASS; IDENTITY_STABLE=True")
            print("G06-31E3A1 PASS; NO_API_HANDSHAKE")
            return 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--confirm-isolated-paper-observation", action="store_true")
    parser.add_argument("--expect", choices=("LOGIN", "CONNECTED"), required=True)
    args = parser.parse_args()
    if os.name != "nt" or not args.confirm_isolated_paper_observation:
        print("G06-31E3A1 BLOCKED; WINDOWS_AND_CONFIRMATION_REQUIRED")
        return 2
    try:
        return run(Observation(args.expect))
    except (Exception, KeyboardInterrupt) as exc:
        print(f"G06-31E3A1 BLOCKED; ERROR_TYPE={type(exc).__name__}")
        if isinstance(exc, RuntimeError) and str(exc) in {
            "JAB_WORKER_FAILED", "JAB_WORKER_TIMEOUT", "JAB_WORKER_PROTOCOL",
            "TARGET_ABSENT_OR_AMBIGUOUS", "TARGET_IDENTITY_MISMATCH",
            "INITIAL_CONTEXT_INVALID", "OBSERVATION_OR_CONTEXT_MISMATCH",
            "IDENTITY_CHANGED", "TARGET_CHANGED",
        }:
            print(str(exc))
        print("CHECK_UI_MANUALLY; NO_RETRY")
        return 2
    finally:
        print("launch_actions=0 submit_actions=0 broker_requests=0")


if __name__ == "__main__":
    raise SystemExit(main())
