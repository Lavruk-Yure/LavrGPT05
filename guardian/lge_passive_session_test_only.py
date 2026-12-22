"""G07-05B-05H-06-02 TEST_ONLY. Passive monitoring after an authorized login.

Reuse H03 inventory and the H04 owned process handle. Report lifecycle changes
until STOP. No UI actions, launch, password access or recovery dispatch.
"""

import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from enum import StrEnum

from guardian.lge_monitor_test_only import Observation, State


class SessionState(StrEnum):
    MONITORING = "MONITORING"
    AUXILIARY_ACTIVE = "AUXILIARY_ACTIVE"
    DEGRADED = "DEGRADED"
    RESTART_WAIT = "RESTART_WAIT"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"
    UNKNOWN = "UNKNOWN"
    BLOCKED = "BLOCKED"
    OPERATOR_REQUIRED = "OPERATOR_REQUIRED"
    STOPPED = "STOPPED"


@dataclass(frozen=True)
class SessionStatus:
    state: SessionState
    observation: Observation | None = None
    reason: str = ""

    def diagnostic(self, *, recovery_enabled=False):
        if self.observation is None:
            return f"TEST_ONLY {self.state} NO_KILL NO_RELAUNCH"
        obs = self.observation
        action = "NO_RELAUNCH"
        if recovery_enabled:
            if self.state == SessionState.RECOVERY_REQUIRED:
                action = "CHECK_RECOVERY"
            elif self.state not in (
                SessionState.BLOCKED, SessionState.OPERATOR_REQUIRED,
            ):
                action = "RECOVERY_ENABLED"
        return (
            f"TEST_ONLY {self.state} OBS={obs.state} MEMBERS={obs.members} "
            f'REASON={self.reason or obs.reason or "-"} {action}'
        )


class PassiveSession:
    """Track only the group that H05 successfully authenticated."""

    def __init__(self, controller, fence):
        parent = controller.guard.parent.target
        child = controller.guard.child.target
        self.owned_pair = ((parent.pid, parent.created), (child.pid, child.created))
        if (
            parent.pid != controller.process.pid
            or child.pid == parent.pid
            or min(parent.pid, child.pid, parent.created, child.created) <= 0
        ):
            raise RuntimeError("LGE_CONTEXT_LOST")
        self.monitor = controller.monitor
        self.process = controller.process
        self.cancel = controller.cancel
        self.fence = fence
        self.blocked_reason = ""
        self.operator_reason = ""
        self.confirmed_loss = False

    def tick(self):
        """Sample process inventory and fence; never dispatch a recovery."""
        if self.cancel.is_set():
            return SessionStatus(SessionState.STOPPED)
        obs = self.monitor.poll()
        if self.cancel.is_set():
            return SessionStatus(SessionState.STOPPED)

        # A valid replacement cannot acquire the old session's authority.
        if obs.replacement or any(m not in self.owned_pair for m in obs.members):
            self.blocked_reason = "UNOWNED_GROUP"
        elif self.confirmed_loss and obs.members:
            self.blocked_reason = "GROUP_REAPPEARED_AFTER_LOSS"

        try:
            if self.fence.pending() is not False:
                self.operator_reason = "FENCE_PENDING"
        except (OSError, RuntimeError, ValueError, sqlite3.Error):
            self.operator_reason = "FENCE_UNAVAILABLE"

        if self.cancel.is_set():
            return SessionStatus(SessionState.STOPPED)
        if self.operator_reason:
            return SessionStatus(
                SessionState.OPERATOR_REQUIRED, obs, self.operator_reason
            )
        if self.blocked_reason:
            return SessionStatus(SessionState.BLOCKED, obs, self.blocked_reason)

        if obs.state in (State.PROCESS_READY, State.AUXILIARY_ACTIVE):
            if obs.members != self.owned_pair:
                return SessionStatus(SessionState.UNKNOWN, obs, "PAIR_UNVERIFIED")
            state = (
                SessionState.MONITORING
                if obs.state == State.PROCESS_READY
                else SessionState.AUXILIARY_ACTIVE
            )
            return SessionStatus(state, obs)
        if obs.state in (State.DEGRADED, State.STARTING) and len(obs.members) == 1:
            return SessionStatus(SessionState.DEGRADED, obs)
        if obs.state == State.RESTART_WAIT and not obs.members:
            return SessionStatus(SessionState.RESTART_WAIT, obs)
        if obs.state == State.LOST and not obs.members:
            try:
                exited = self.process.poll() is not None
            except (OSError, RuntimeError, ValueError):
                exited = False
            if self.cancel.is_set():
                return SessionStatus(SessionState.STOPPED)
            if exited:
                self.confirmed_loss = True
                return SessionStatus(
                    SessionState.RECOVERY_REQUIRED, obs, "GROUP_ABSENT_PARENT_EXITED"
                )
            return SessionStatus(SessionState.UNKNOWN, obs, "PARENT_EXIT_UNVERIFIED")
        if obs.state == State.CONFLICT:
            return SessionStatus(SessionState.BLOCKED, obs)
        return SessionStatus(SessionState.UNKNOWN, obs)

    def changes(
        self, *, on_session_blocked: Callable[[], None] | None = None,
    ) -> Iterator[SessionStatus]:
        """Yield transitions after notifying the RUN owner of a latched block."""
        previous = None
        notified = False
        while True:
            status = self.tick()
            # A transient inventory conflict can resolve on the next poll.
            if not notified and (self.operator_reason or self.blocked_reason):
                if on_session_blocked is not None:
                    on_session_blocked()
                notified = True
            if status != previous:
                yield status
                previous = status
            if status.state == SessionState.STOPPED:
                return
            self.cancel.wait(1.0)

    def run(self, *, on_session_blocked: Callable[[], None] | None = None) -> int:
        """Report transitions until STOP without taking any launch action."""
        for status in self.changes(on_session_blocked=on_session_blocked):
            print(status.diagnostic(), flush=True)
        return 0
