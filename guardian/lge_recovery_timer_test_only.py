"""guardian.lge_recovery_timer_test_only, G07-05B-05H-06-05-01.

Use one timer per RUN. After each verified login call authenticated(), then
feed every PassiveSession.tick().state, including unchanged observations.
The caller can claim a due attempt with a fresh confirmed loss after checking
the broker, group, fence, RUN and password. The timer only accounts for time
and attempts. It never starts a process, submits credentials or waits.

Each claim counts for exactly 900 seconds. The delay returns to its initial
value after 900 seconds of continuous healthy observations. A fourth loss
within the window blocks further attempts until the next RUN.
"""

import math
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum

from guardian.lge_passive_session_test_only import SessionState

DELAYS = (10, 30, 60)
WINDOW_SECONDS = 15 * 60
STABLE_SECONDS = 15 * 60


class TimerState(StrEnum):
    """Timing decisions for the serialized RUN owner."""

    AWAITING_AUTH = "AWAITING_AUTH"
    TRACKING = "TRACKING"
    WAITING = "WAITING"
    DUE = "DUE"
    CLAIMED = "CLAIMED"
    RECOVERY_LIMIT_REACHED = "RECOVERY_LIMIT_REACHED"
    STOPPED = "STOPPED"


@dataclass(frozen=True)
class Timing:
    """Counts after this observation, with the remaining delay in seconds."""

    state: TimerState
    attempts_in_window: int
    consecutive_attempts: int
    remaining: float = 0.0


class RecoveryTimer:
    """Account for one claim per authenticated LGE group within a single RUN."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic):
        self._clock = clock
        self._last_time: float | None = None
        self._claims: deque[float] = deque()
        self._consecutive = 0
        self._stable_since: float | None = None
        self._missing_since: float | None = None
        self._awaiting_auth = True
        self._terminal: TimerState | None = None

    def authenticated(self) -> None:
        """Arm after initial login or successful recovery, preserving prior claims."""
        if self._terminal is not None or not self._awaiting_auth:
            raise RuntimeError("RECOVERY_AUTH_OUT_OF_SEQUENCE")
        self._awaiting_auth = False

    def _sample_time(self) -> float:
        now = self._clock()
        if not math.isfinite(now) or (
            self._last_time is not None and now < self._last_time
        ):
            self._terminal = TimerState.STOPPED
            raise RuntimeError("RECOVERY_CLOCK_INVALID")
        self._last_time = now
        while self._claims and now - self._claims[0] >= WINDOW_SECONDS:
            self._claims.popleft()
        return now

    def _result(self, state: TimerState, remaining: float = 0.0) -> Timing:
        return Timing(state, len(self._claims), self._consecutive, remaining)

    def tick(self, state: SessionState, *, claim: bool = False) -> Timing:
        """Report the timing and count each attempt when the caller claims it."""
        if state is SessionState.STOPPED or self._terminal is TimerState.STOPPED:
            self._terminal = TimerState.STOPPED
            return self._result(self._terminal)
        now = self._sample_time()
        if self._terminal is not None:
            return self._result(self._terminal)
        if self._awaiting_auth:
            return self._result(TimerState.AWAITING_AUTH)
        return self._observe(state, now, claim)

    def _observe(self, state: SessionState, now: float, claim: bool) -> Timing:
        if state in (SessionState.MONITORING, SessionState.AUXILIARY_ACTIVE):
            self._missing_since = None
            if self._stable_since is None:
                self._stable_since = now
            if now - self._stable_since >= STABLE_SECONDS:
                self._consecutive = 0
            return self._result(TimerState.TRACKING)

        self._stable_since = None
        if state not in (SessionState.RESTART_WAIT, SessionState.RECOVERY_REQUIRED):
            self._missing_since = None
            return self._result(TimerState.TRACKING)

        # Include H03 absence grace in the delay, never authorize on grace alone.
        if self._missing_since is None:
            self._missing_since = now
        delay = DELAYS[min(self._consecutive, len(DELAYS) - 1)]
        remaining = max(0.0, delay - (now - self._missing_since))
        if state is not SessionState.RECOVERY_REQUIRED:
            return self._result(TimerState.WAITING, remaining)
        if len(self._claims) >= len(DELAYS):
            self._terminal = TimerState.RECOVERY_LIMIT_REACHED
            return self._result(self._terminal)
        if remaining > 0:
            return self._result(TimerState.WAITING, remaining)

        match claim:
            case True:
                self._claims.append(now)
                self._consecutive += 1
                self._missing_since = None
                self._awaiting_auth = True
                return self._result(TimerState.CLAIMED)
            case _:
                return self._result(TimerState.DUE)
