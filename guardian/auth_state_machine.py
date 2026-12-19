"""G05-19: модель авторизації та пасивний Paper READY; TEST_ONLY."""

import argparse
import math
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

from guardian.jab_ready_probe import (
    PORT_STATES,
    port_snapshot,
    probe_tree,
    target_windows,
)
from guardian.java_access_bridge import NativeJAB, select_target
from guardian.LGE_Guardian import DEFAULT_GATEWAY, resolve_profiles
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.windows_backend import WindowsBackend


class Observation(StrEnum):
    STARTING = "STARTING"
    LOGIN = "LOGIN"  # Лише після перевірки повної Paper-форми.
    MFA = "MFA"  # Лише явне підтвердження інтерфейсом; не таймаут.
    WAIT_API = "WAIT_API"
    CONNECTED = "CONNECTED"
    PAPER_UI_AUTHENTICATED = "PAPER_UI_AUTHENTICATED"  # TEST_ONLY, не READY
    DISCONNECTED = "DISCONNECTED"
    UNKNOWN = "UNKNOWN"
    CONFLICT = "CONFLICT"


class AuthState(StrEnum):
    STOP = "STOP"
    STARTING = "STARTING"
    WAIT_LOGIN = "WAIT_LOGIN"
    WAIT_CREDENTIALS = "WAIT_CREDENTIALS"
    AUTHENTICATING = "AUTHENTICATING"
    WAIT_AUTH = "WAIT_AUTH"
    WAIT_API = "WAIT_API"
    READY = "READY"
    PAPER_UI_LAST_READY = "PAPER_UI_LAST_READY"
    WAIT_BROKER = "WAIT_BROKER"
    UNKNOWN = "UNKNOWN"
    BLOCKED = "BLOCKED"
    OPERATOR_REQUIRED = "OPERATOR_REQUIRED"


@dataclass(frozen=True)
class Decision:
    state: AuthState
    submit_once: bool = False


class AuthMachine:
    """Один екземпляр на перевірену ідентичність процесу; без I/O.

    Дозвіл submit_once споживається до передачі виконавцю. Повтору немає
    навіть після STOP. Виклики серіалізовані; інтеграція ще не активна.
    """

    def __init__(self, *, auth_timeout: float = 90):
        if not math.isfinite(auth_timeout) or auth_timeout <= 0:
            raise ValueError("INVALID_AUTH_TIMEOUT")
        self.auth_timeout = auth_timeout
        self._last_now: float | None = None
        self._deadline: float | None = None
        self._attempted = False
        self._reported = False
        self._manual = False
        self._seen_ready = False
        self._external_activity = False

    def _clock(self, now: float) -> None:
        if (
            not math.isfinite(now)
            or self._last_now is not None
            and now < self._last_now
        ):
            raise ValueError("INVALID_MONOTONIC_TIME")
        self._last_now = now

    def report_submission(self, *, reported: bool, now: float) -> None:
        """Негативний/невідомий результат не дозволяє повторити дію."""
        if type(reported) is not bool:
            raise ValueError("INVALID_SUBMISSION_RESULT")
        self._clock(now)
        if not self._attempted or self._reported or self._manual:
            raise RuntimeError("NO_PENDING_SUBMISSION")
        self._reported = True
        if not reported or self._deadline is None or now >= self._deadline:
            self._manual = True

    def step(
        self,
        observation: Observation,
        *,
        now: float,
        run: bool,
        credentials_present: bool = False,
        authorize_submission: bool = False,
    ) -> Decision:
        if any(
            type(flag) is not bool
            for flag in (
                run,
                credentials_present,
                authorize_submission,
            )
        ):
            raise ValueError("INVALID_AUTH_FLAGS")
        self._clock(now)
        if not isinstance(observation, Observation):
            raise ValueError("INVALID_OBSERVATION")
        if self._deadline is not None and now >= self._deadline:
            self._manual = True
        if not run:
            if self._attempted and not self._seen_ready:
                self._manual = True
            return Decision(AuthState.STOP)
        if observation == Observation.CONFLICT:
            self._manual = True
            return Decision(AuthState.BLOCKED)
        if self._manual:
            return Decision(AuthState.OPERATOR_REQUIRED)
        if observation == Observation.CONNECTED:
            if self._attempted and not self._reported:
                return Decision(AuthState.AUTHENTICATING)
            self._seen_ready = True
            self._deadline = None
            return Decision(AuthState.READY)
        if observation in (Observation.UNKNOWN, Observation.PAPER_UI_AUTHENTICATED):
            return Decision(AuthState.UNKNOWN)
        if observation == Observation.MFA:
            if not self._attempted:
                self._external_activity = True
            return Decision(AuthState.WAIT_AUTH)
        if observation == Observation.DISCONNECTED:
            if not self._attempted:
                self._external_activity = True
            return Decision(AuthState.WAIT_BROKER)
        if self._attempted and not self._seen_ready:
            if not self._reported:
                return Decision(AuthState.AUTHENTICATING)
            return Decision(AuthState.WAIT_API)
        if observation == Observation.WAIT_API:
            if not self._attempted:
                self._external_activity = True
            return Decision(AuthState.WAIT_API)
        if observation == Observation.STARTING:
            return Decision(AuthState.STARTING)
        if self._seen_ready or self._attempted or self._external_activity:
            return Decision(AuthState.OPERATOR_REQUIRED)
        if not credentials_present:
            return Decision(AuthState.WAIT_CREDENTIALS)
        if not authorize_submission:
            return Decision(AuthState.WAIT_LOGIN)
        self._attempted = True
        self._deadline = now + self.auth_timeout
        return Decision(AuthState.AUTHENTICATING, submit_once=True)


@dataclass(frozen=True)
class StatusRows:
    api: str
    market: str
    historical: str


def status_rows(hits) -> StatusRows | None:
    """Зіставлення label за спільним контейнером рядків G05-17."""
    visible = [hit for hit in hits if hit[5]]
    if any(
        hit[1] == "dialog"
        or hit[2] in {"paper log in", "live log in"}
        or hit[1] == "password text"
        for hit in visible
    ):
        return None
    if sum(hit[:3] == ((), "frame", "ibkr gateway") for hit in visible) != 1:
        return None
    labels = [hit for hit in visible if hit[1] == "label"]
    if len({hit[0] for hit in labels}) != len(labels):
        return None
    by_path = {hit[0]: hit[2] for hit in labels}
    names = (
        "interactive brokers api server",
        "market data farm",
        "historical data farm",
    )
    values = []
    container = None
    for name in names:
        paths = [hit[0] for hit in labels if hit[2] == name]
        if len(paths) != 1 or len(paths[0]) < 2 or paths[0][-1] != 0:
            return None
        row = paths[0][:-1]
        if container is None:
            container = row[:-1]
        if container != row[:-1]:
            return None
        value = by_path.get((*row, 1, 1))
        if value is None:
            return None
        values.append(value)
    if values[0] not in {"connected", "disconnected", "connecting"}:
        return None
    farms = {
        "on",
        "off",
        "inactive",
        "on: [redacted]",
        "off: [redacted]",
        "inactive: [redacted]",
    }
    if any(value not in farms for value in values[1:]):
        return None
    return StatusRows(*values)


def classify(rows, before, after) -> Observation:
    """Пасивна готовність; 4002 не доводить тип облікового запису."""
    if (
        before != after
        or len(after) != 2
        or any(value not in PORT_STATES for value in after)
    ):
        return Observation.UNKNOWN
    live, paper = after
    if live != "NOT_LISTENING" or paper == "LISTENER_CONFLICT":
        return Observation.CONFLICT
    if rows is None:
        return Observation.UNKNOWN
    if rows.api == "disconnected":
        return Observation.DISCONNECTED
    if rows.api == "connecting":
        return Observation.WAIT_API
    if rows.api == "connected" and paper == "LISTENING_OWNED":
        return Observation.CONNECTED
    return Observation.UNKNOWN


def worker(args):
    profiles, _ = resolve_profiles(args.config, {"IB_GATEWAY": args.gateway})
    path = profiles["IB_GATEWAY"] or DEFAULT_GATEWAY
    backend = WindowsBackend([path])
    target = select_target(backend, path)
    guard = IdentityGuard(WindowsIdentityAPI(), "IB_GATEWAY", path, target.pid)
    windows = target_windows(target.pid)

    def verify():
        identity = guard.verify()
        if (
            identity.session_id != target.session_id
            or select_target(backend, path) != target
            or target_windows(target.pid) != windows
        ):
            raise RuntimeError("TARGET_CHANGED")

    verify()
    before = port_snapshot(backend, target.pid)
    rows = None
    if len(windows) == 1:
        dll = Path(path).parent / "jre" / "bin" / "windowsaccessbridge-64.dll"
        api = NativeJAB(dll)
        verify()
        vm, root = api.root(windows[0])
        _, hits = probe_tree(api, vm, root)
        rows = status_rows(hits)
    verify()
    after = port_snapshot(backend, target.pid)
    verify()
    observation = classify(rows, before, after)
    decision = AuthMachine().step(observation, now=time.monotonic(), run=True)
    print("G05-19 READ_ONLY; PROFILE=IB_GATEWAY; PAPER_PORT_LAYOUT")
    print(f"PID={target.pid} SESSION={target.session_id} IDENTITY_STABLE=True")
    if rows:
        print(f"API={rows.api} MARKET={rows.market} HISTORICAL={rows.historical}")
    print(f"4001={after[0]} 4002={after[1]} ports_stable={before == after}")
    print(f"OBSERVATION={observation.value} STATE={decision.state.value}")
    print("PASSIVE_ONLY; ACCOUNT_MODE_NOT_VERIFIED; NO_API_HANDSHAKE")
    print("submit_actions=0 credential_value_reads=0 broker_requests=0")
    return 0 if decision.state == AuthState.READY else 3


def main():
    parser = argparse.ArgumentParser(description="G05-19 READ_ONLY state probe")
    parser.add_argument("--config")
    parser.add_argument("--gateway")
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if os.name != "nt":
        print("G05-19 BLOCKED: WINDOWS_REQUIRED")
        return 2
    if args.worker:
        try:
            return worker(args)
        except (Exception, KeyboardInterrupt) as exc:
            print(f"G05-19 BLOCKED: {type(exc).__name__}; STATE=UNKNOWN")
            return 2
    try:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "guardian.auth_state_machine",
                *sys.argv[1:],
                "--worker",
            ],
            timeout=60,
            check=False,
        ).returncode
    except (subprocess.TimeoutExpired, KeyboardInterrupt, OSError):
        print("G05-19 INTERRUPTED; STATE=UNKNOWN; NO_ACTIONS")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
