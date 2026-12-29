"""G07-05B-05H-06-06-02 TEST_ONLY. Serialized Paper recovery model.

Start after an authorized initial login. Feed immutable synthetic snapshots.
Poll proposes a ticket. Claim rechecks a fresh snapshot and reserves one
attempt. Finish accepts only the matching verified generation. No executable
actions, passwords, API calls, native workers or changes to persistent fences.
"""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from math import isfinite
from time import monotonic

from guardian.lge_passive_session_test_only import SessionState
from guardian.lge_recovery_timer_test_only import RecoveryTimer, TimerState


class Phase(StrEnum):
    MONITORING = 'MONITORING'
    LINK_UNVERIFIED = 'LGE_LINK_UNVERIFIED'
    WAIT = 'WAIT'
    BROKER = 'RECOVER_BROKER'
    LGE = 'RECOVER_LGE'
    BUSY = 'BUSY'
    BLOCKED = 'BLOCKED'
    STOPPED = 'STOPPED'


@dataclass(frozen=True)
class Process:
    """PID plus creation time within the verified RUN context."""

    pid: int
    created: int


@dataclass(frozen=True)
class Paper:
    """Profile and endpoint pinned by the operator."""

    profile: str
    port: int
    path: str


Pair = tuple[Process, Process]


@dataclass(frozen=True)
class Snapshot:
    """Evidence supplied by a trusted simulator. Missing evidence denies progress."""

    paper: Paper
    broker: Process | None
    pair: Pair | None
    state: SessionState
    listener: bool = False
    paper_ui: bool = False
    broker_exit: Process | None = None
    parent_exit: Process | None = None
    port_free: bool = False
    inventory_ok: bool = False
    fences_clear: bool = False
    link_generation: Process | None = None
    link_pair: Pair | None = None
    lge_ui: bool = False
    stop: bool = False


@dataclass(frozen=True)
class Decision:
    """Only the exact proposed instance can be claimed by its RUN owner."""

    phase: Phase
    reason: str = ''
    remaining: float = 0.0
    epoch: int = 0


HEALTHY = (SessionState.MONITORING, SessionState.AUXILIARY_ACTIVE)
MISSING = (SessionState.RESTART_WAIT, SessionState.RECOVERY_REQUIRED)


def valid(process):
    return (isinstance(process, Process) and type(process.pid) is int
            and type(process.created) is int and min(process.pid, process.created) > 0)


def valid_pair(pair):
    return (isinstance(pair, tuple) and len(pair) == 2 and all(map(valid, pair))
            and pair[0].pid != pair[1].pid and pair[0].created < pair[1].created)


def ready(view):
    return (valid(view.broker) and view.listener is True and view.paper_ui is True
            and view.port_free is False and view.broker_exit is None)


class JointRun:
    """One owner per RUN. A ticket models permission only for a single dispatch."""

    def __init__(self, initial: Snapshot, *, owned: bool,
                 clock: Callable[[], float] = monotonic):
        paper = initial.paper
        if (paper.profile not in ('TWS', 'IB_GATEWAY') or not paper.path
                or type(paper.port) is not int or not 1 <= paper.port <= 65535
                or initial.stop is not False or initial.inventory_ok is not True
                or initial.fences_clear is not True or not ready(initial)
                or not valid_pair(initial.pair) or initial.state not in HEALTHY
                or any(row.pid == initial.broker.pid for row in initial.pair)
                or initial.lge_ui is not True or initial.parent_exit is not None):
            raise ValueError('INITIAL_CONTEXT_REQUIRED')
        self.paper = paper
        self.broker = initial.broker
        self.owned = owned is True
        self.pair = initial.pair
        self.epoch = 1
        self.broker_attempts = 0
        self.lge_attempts = 0
        self.clock = clock
        self.last = None
        self.timer = RecoveryTimer(clock=lambda: self.last)
        self.timer.authenticated()
        self.ticket = None
        self.active = None
        self.terminal = None
        self.lost = False
        self.exited = False
        self.secrets_available = True

    def _end(self, reason: str, phase: Phase = Phase.BLOCKED) -> Decision:
        self.ticket = self.active = None
        self.secrets_available = False
        self.terminal = Decision(phase, reason)
        return self.terminal

    def stop(self):
        """Revoke all simulated permissions, including outstanding results."""
        return self._end('STOP', Phase.STOPPED)

    def abort(self, ticket: Decision | None) -> Decision:
        """Latch failure or timeout of an active operation without retry."""
        if ticket is None or ticket is not self.active:
            return self.terminal or Decision(Phase.WAIT, 'STALE_RESULT')
        return self._end('OPERATOR_REQUIRED')

    def _gate(self, view):
        if view.stop is not False or view.state is SessionState.STOPPED:
            return self.stop()
        if self.terminal is not None:
            return self.terminal
        now = self.clock()
        if not isfinite(now) or (self.last is not None and now < self.last):
            return self._end('CLOCK_INVALID')
        self.last = now
        if valid(view.broker) and valid_pair(view.pair) and any(
            member.pid == view.broker.pid for member in view.pair
        ):
            return self._end('PID_CONFLICT')
        if view.fences_clear is not True:
            return self._end('FENCE_UNVERIFIED')
        if view.inventory_ok is not True or view.paper != self.paper:
            return self._end('CONTEXT_CHANGED')
        if not isinstance(view.state, SessionState) or view.state in (
            SessionState.BLOCKED, SessionState.OPERATOR_REQUIRED,
        ):
            return self._end('SESSION_BLOCKED')
        return None

    def _group_matches(self, view):
        if self.lost:
            return (view.pair is None and view.parent_exit == self.pair[0]
                    and view.state == SessionState.RECOVERY_REQUIRED)
        return (view.pair == self.pair and view.parent_exit is None
                and view.state in HEALTHY)

    def _loss(self, view):
        if view.pair is not None:
            if self.lost or view.pair != self.pair or view.state in MISSING:
                return self._end('UNOWNED_GROUP')
            if view.parent_exit is not None:
                return self._end('EXIT_CONFLICT')
        elif view.state in HEALTHY:
            return self._end('PAIR_MISSING')
        if view.state is SessionState.RECOVERY_REQUIRED:
            if view.parent_exit != self.pair[0]:
                return self._end('PARENT_UNVERIFIED')
            self.lost = True
        return None

    def _propose(self, phase):
        self.ticket = Decision(phase, epoch=self.epoch)
        return self.ticket

    def poll(self, view: Snapshot) -> Decision:
        """Consume a snapshot and invalidate any older unclaimed proposal."""
        self.ticket = None
        gate = self._gate(view)
        if gate:
            return gate
        if self.active is not None:
            if self.active.phase == Phase.LGE and (
                view.broker != self.broker or not ready(view)
            ):
                return self._end('BROKER_LOST_DURING_LOGIN')
            if self.active.phase == Phase.BROKER and (
                not self._group_matches(view)
            ):
                return self._end('GROUP_CHANGED_DURING_RECOVERY')
            return Decision(Phase.BUSY)
        loss = self._loss(view)
        if loss:
            return loss
        if view.broker is None:
            return self._broker_loss(view)
        if self.exited or view.broker != self.broker or not ready(view):
            return self._end('BROKER_UNVERIFIED')
        linked = (view.link_generation == self.broker and view.link_pair == self.pair
                  and view.lge_ui is True)
        observation = view.state
        if observation in HEALTHY and not linked:
            observation = SessionState.UNKNOWN
        timing = self.timer.tick(observation)
        if timing.state == TimerState.RECOVERY_LIMIT_REACHED:
            return self._end('RECOVERY_LIMIT_REACHED')
        if timing.state == TimerState.DUE:
            return self._propose(Phase.LGE)
        if view.state in HEALTHY:
            return Decision(Phase.MONITORING if linked else Phase.LINK_UNVERIFIED)
        return Decision(Phase.WAIT, str(view.state), timing.remaining)

    def _broker_loss(self, view):
        if (not self.owned or view.broker_exit != self.broker
                or view.port_free is not True or view.listener is not False
                or view.paper_ui is not False):
            return self._end('BROKER_EXIT_UNVERIFIED')
        if self.broker_attempts:
            return self._end('BROKER_LIMIT_REACHED')
        self.exited = True
        # Preserve absence time but never reserve an LGE launch here.
        state = view.state if view.state in MISSING else SessionState.UNKNOWN
        timing = self.timer.tick(state)
        if timing.state == TimerState.RECOVERY_LIMIT_REACHED:
            return self._end('RECOVERY_LIMIT_REACHED')
        if view.state not in HEALTHY and view.state != SessionState.RECOVERY_REQUIRED:
            return Decision(Phase.WAIT, 'GROUP_TRANSITION')
        return self._propose(Phase.BROKER)

    def claim(self, ticket: Decision, fresh: Snapshot) -> Decision:
        """Serialize one dispatch after a second independent observation."""
        if fresh.stop is not False or fresh.state is SessionState.STOPPED:
            return self.stop()
        if ticket is None or ticket is not self.ticket:
            return self.terminal or Decision(Phase.WAIT, 'STALE_TICKET')
        result = self.poll(fresh)
        self.ticket = None
        if result.phase != ticket.phase or result.epoch != ticket.epoch:
            return result if result.phase not in (Phase.LGE, Phase.BROKER) else (
                Decision(Phase.WAIT, 'REPLAN')
            )
        if ticket.phase == Phase.BROKER:
            self.broker_attempts += 1
        else:
            timing = self.timer.tick(fresh.state, claim=True)
            if timing.state != TimerState.CLAIMED:
                return self._end('CLAIM_DENIED')
            self.lge_attempts += 1
        self.active = ticket
        return Decision(Phase.BUSY, str(ticket.phase), epoch=self.epoch)

    def finish(self, ticket: Decision, view: Snapshot, *, launched: Process,
               authenticated: bool) -> Decision:
        """Consume a verified model outcome. Reject duplicate and stale completions."""
        if view.stop is not False or view.state is SessionState.STOPPED:
            return self.stop()
        if ticket is None or ticket is not self.active:
            return self.terminal or Decision(Phase.WAIT, 'STALE_RESULT')
        gate = self._gate(view)
        if gate:
            return gate
        self.active = None
        if authenticated is not True or not valid(launched) or not ready(view):
            return self._end('OUTCOME_UNVERIFIED')
        if ticket.phase == Phase.BROKER:
            if (view.broker != launched or launched.created <= self.broker.created
                    or not self._group_matches(view)):
                return self._end('BROKER_GENERATION_INVALID')
            self.broker = launched
            self.exited = False
        else:
            if (view.broker != self.broker or not valid_pair(view.pair)
                    or view.pair[0] != launched or view.state not in HEALTHY
                    or view.lge_ui is not True
                    or launched.created <= self.pair[1].created):
                return self._end('LGE_GENERATION_INVALID')
            self.pair = view.pair
            self.lost = False
            self.timer.authenticated()
        self.epoch += 1
        return self.poll(view)
