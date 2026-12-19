"""G07-05B-05F-07 TEST_ONLY: пасивні переходи LGE після READY."""

import os

from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import executable_key
from guardian.process_identity import IdentityGuard, NativeIdentity
from guardian.recovery_native_session import GATEWAY, TWS


LGE_STARTUP_TIMEOUT = 10.0
_CANDIDATE_ERRORS = {
    'COEXISTENCE_INVENTORY_INVALID', 'COEXISTENCE_INVENTORY_CHANGED',
    'LGE_GROUP_CHANGED', 'LGE_GROUP_INVALID', 'JAB_WORKER_FAILED',
}


class ReadyLgeStartup:
    """Поява або завершення відомої групи LGE; без активного dispatch."""

    def __init__(self, adapter, *, quiet_tws=False):
        self.adapter = adapter
        self._profile = TWS if quiet_tws else GATEWAY
        self._quiet_tws = quiet_tws
        self.backend = adapter.backend
        self.fence = adapter.fence
        self._closing_group = False
        self._deadline: float | None = None
        self._pinned: tuple[NativeIdentity, ...] = ()

    def _check_broker(self, guard: IdentityGuard) -> NativeIdentity:
        if (self.adapter.profile != self._profile
                or not self.backend.test_coexistence
                or guard.profile != self._profile
                or guard.path != executable_key(self.adapter.path)
                or guard.owner_pid != os.getpid()
                or self.fence.pending()
                or self.backend.session_provider() != self.backend.session_id):
            raise RuntimeError('LGE_WAIT_CONTEXT_DENIED')
        target = guard.verify()
        children = [
            child for child in self.backend.children
            if child.pid == target.pid
            and executable_key(child.args[0]) == guard.path
        ]
        if len(children) != 1 or children[0].poll() is not None:
            raise RuntimeError('LGE_WAIT_TWS_NOT_OWNED' if self._quiet_tws
                               else 'LGE_WAIT_GATEWAY_NOT_OWNED')
        return target

    def _snapshot(self, guard: IdentityGuard) -> tuple[NativeIdentity, ...]:
        """Часткова група лише для очікування, не для context/worker args."""
        target = self._check_broker(guard)
        paths = self.adapter.paths
        lge_path = executable_key(paths['LGE'])
        broker = []
        identities = []
        seen = set()
        # Повний inventory: сторонній брокер/шлях/сеанс завжди відмова.
        for entry in self.backend.snapshot():
            if (entry.pid <= 0 or entry.pid in seen
                    or entry.session_id != self.backend.session_id):
                raise RuntimeError('LGE_WAIT_INVENTORY_INVALID')
            seen.add(entry.pid)
            key = executable_key(entry.executable)
            if key == guard.path:
                broker.append(entry.pid)
            elif key == lge_path:
                member = IdentityGuard(
                    guard.api, 'LGE', paths['LGE'], entry.pid,
                    owner_pid=guard.owner_pid,
                )
                if member.owner != guard.owner:
                    raise RuntimeError('LGE_WAIT_OWNER_CHANGED')
                identities.append(member.verify())
            else:
                raise RuntimeError('LGE_WAIT_INVENTORY_CONFLICT')
        if broker != [target.pid] or len(identities) > 2:
            raise RuntimeError('LGE_WAIT_INVENTORY_INVALID')
        if self._check_broker(guard) != target:
            raise RuntimeError('LGE_WAIT_TWS_CHANGED' if self._quiet_tws
                               else 'LGE_WAIT_GATEWAY_CHANGED')
        return tuple(sorted(identities, key=lambda item: item.pid))

    def _check_members(self, identities: tuple[NativeIdentity, ...]):
        previous, current = set(self._pinned), set(identities)
        valid = current <= previous if self._closing_group else previous <= current
        if not valid:
            raise RuntimeError('LGE_WAIT_GROUP_CHANGED')
        self._pinned = identities

    @property
    def _event(self):
        return 'LGE_SHUTDOWN' if self._closing_group else 'LGE_STARTUP'

    def _end(self, status: AuthState | None, guard: IdentityGuard,
             reason: str) -> AuthState | None:
        self._deadline = None
        self._pinned = ()
        print(f'{self._event}_{reason}; PROFILE={self._profile}; '
              f'PID={guard.target.pid}; NO_ACTIVE_ACTION', flush=True)
        self._closing_group = False
        return status

    def __call__(self, guard: IdentityGuard, exc: Exception | None) -> AuthState | None:
        if exc is not None:
            # Не довіряємо тексту діагностики як доказу: потрібен inventory.
            known = self.adapter.ready_lge_members
            candidate = isinstance(exc, RuntimeError) and str(exc) in _CANDIDATE_ERRORS
            # TEST_ONLY G07-05B-05G-29-01: access denied під час exit LGE
            # лише привід перевірити повний inventory, не доказ переходу.
            access_denied = (
                self._quiet_tws and isinstance(exc, PermissionError)
                and getattr(exc, 'winerror', None) == 5
            )
            if (self._deadline is not None or known is None
                    or not (candidate or access_denied)):
                return None
            try:
                current = self._snapshot(guard)
            except (OSError, RuntimeError, ValueError):
                return None
            if not known and current:
                self._closing_group = False
            elif len(known) == 2 and len(current) < 2 and set(current) <= set(known):
                self._closing_group = True
            else:
                return None
            self._pinned = current
            self._deadline = self.adapter.clock() + LGE_STARTUP_TIMEOUT
            print(f'{self._event}_WAIT; PROFILE={self._profile}; '
                  f'PID={guard.target.pid}; MEMBERS={len(self._pinned)}; '
                  f'TIMEOUT={LGE_STARTUP_TIMEOUT}; '
                  'NO_ACTIVE_ACTION', flush=True)
            return AuthState.UNKNOWN

        if self._deadline is None:
            return None
        if self.adapter.clock() >= self._deadline:
            return self._end(None, guard, 'TIMEOUT')
        try:
            identities = self._snapshot(guard)
            self._check_members(identities)
            waiting = bool(identities) if self._closing_group else len(identities) == 1
            if waiting:
                return AuthState.UNKNOWN
            # Лише штатний суворий context + пасивний JAB READY probe.
            # Під час очікування core.tick та авторизація не викликаються.
            # У quiet TWS повторний Primary probe не дозволено.
            observation = (
                self.adapter.observe_quiet_tws(guard) if self._quiet_tws
                else self.adapter.observe(guard)
            )
            expected = (
                Observation.PAPER_UI_AUTHENTICATED if self._quiet_tws
                else Observation.CONNECTED
            )
            if observation != expected:
                return self._end(None, guard, 'DENIED')
            if not self.adapter.launched_here(guard):
                return self._end(None, guard, 'DENIED')
            self._check_members(self._snapshot(guard))
            context = self.backend.context
            if context is None or context.lge_members != self._pinned:
                return self._end(None, guard, 'DENIED')
            stamp = context.worker_stamp(guard)
            if self._closing_group:
                if stamp != (0, 0, 0, 0):
                    return self._end(None, guard, 'DENIED')
            else:
                parent_pid, parent_created, child_pid, child_created = stamp
                if {(parent_pid, parent_created), (child_pid, child_created)} != {
                    (member.pid, member.created) for member in self._pinned
                }:
                    return self._end(None, guard, 'DENIED')
            self._check_broker(guard)
        except (OSError, RuntimeError, ValueError):
            return self._end(None, guard, 'DENIED')
        status = AuthState.PAPER_UI_LAST_READY if self._quiet_tws else AuthState.READY
        return self._end(status, guard, 'CONFIRMED')
