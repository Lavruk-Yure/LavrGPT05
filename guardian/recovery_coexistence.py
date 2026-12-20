"""G07-05B-03D1 TEST_ONLY: контекст співіснування брокера та LGE.

Лише спостереження. Не підключено до dispatch, worker або GUI.
Контекст фіксується на одну транзакцію, не на весь час RUN.
"""

import ntpath
import os

from guardian.guardian_config import executable_key
from guardian.lge_process_group import LgeGroupGuard
from guardian.process_identity import IdentityGuard, NativeIdentity
from guardian.recovery_native_session import GATEWAY, TWS, NAMES
from guardian.windows_backend import WindowsBackend


class BrokerCoexistence:
    """Повний inventory, один брокер, відсутній або незмінний LGE group."""

    def __init__(self, profile, paths, *, api, identity_api, session_provider,
                 owner_pid=None):
        if profile not in (GATEWAY, TWS) or set(paths) != set(NAMES):
            raise ValueError('BROKER_PROFILE_REQUIRED')
        if any(ntpath.basename(path).casefold() != NAMES[name]
               for name, path in paths.items()):
            raise ValueError('PROFILE_PATH_MISMATCH')
        if api is None or identity_api is None or not callable(session_provider):
            raise ValueError('EXPLICIT_IO_REQUIRED')
        self.profile = profile
        self._paths = {name: executable_key(path) for name, path in paths.items()}
        self._identity_api = identity_api
        self._owner_pid = os.getpid() if owner_pid is None else owner_pid
        self._backend = WindowsBackend(paths.values(), api=api,
                                       session_provider=session_provider)
        self._owner = identity_api.read(self._owner_pid)
        if (self._owner.pid != self._owner_pid or self._owner.created <= 0
                or not self._owner.sid
                or self._owner.session_id != self._backend.session_id):
            raise RuntimeError('OWNER_IDENTITY_INVALID')
        executable_key(self._owner.executable)
        before = self._scan()
        self._lge: LgeGroupGuard | None = None
        if before[1]:
            self._lge = LgeGroupGuard(
                self._backend, paths['LGE'], api=identity_api,
                owner_pid=self._owner_pid,
            )
            if self._lge.parent.owner != self._owner:
                raise RuntimeError('OWNER_CHANGED')
        self._verify_lge(before[1])
        if self._scan() != before:
            raise RuntimeError('COEXISTENCE_INVENTORY_CHANGED')
        self._verify_owner()

    @property
    def lge_absent(self):
        """Стан групи у вже перевіреному контексті, не новий snapshot."""
        return self._lge is None

    @property
    def lge_members(self) -> tuple[NativeIdentity, ...]:
        """Зафіксовані повні ідентичності у перевіреному контексті."""
        if self._lge is None:
            return ()
        return tuple(sorted(
            (self._lge.parent.target, self._lge.child.target),
            key=lambda member: member.pid,
        ))

    def _verify_owner(self):
        if (self._backend.session_provider() != self._backend.session_id
                or self._identity_api.read(self._owner_pid) != self._owner):
            raise RuntimeError('OWNER_CHANGED')

    def _scan(self):
        """Не відкидаємо сторонні записи за шляхом або session ID."""
        brokers, lge = [], []
        seen = set()
        try:
            entries = self._backend.snapshot()
        except PermissionError as exc:
            # G54 TEST_ONLY: позначаємо тільки збій читання списку процесів.
            if getattr(exc, 'winerror', None) == 31:
                vars(exc)['_inventory_context'] = id(self)
            raise
        for entry in entries:
            if (entry.pid <= 0 or entry.pid in seen
                    or entry.session_id != self._backend.session_id):
                raise RuntimeError('COEXISTENCE_INVENTORY_INVALID')
            seen.add(entry.pid)
            name = ntpath.basename(entry.executable).casefold()
            if name == NAMES['LGE']:
                if executable_key(entry.executable) != self._paths['LGE']:
                    raise RuntimeError('LGE_PATH_CONFLICT')
                lge.append(entry)
            elif (name == NAMES[self.profile]
                  and executable_key(entry.executable) == self._paths[self.profile]):
                brokers.append(entry)
            else:
                raise RuntimeError('BROKER_CONTEXT_CONFLICT')
        if len(brokers) > 1 or len(lge) not in (0, 2):
            raise RuntimeError('COEXISTENCE_INVENTORY_INVALID')
        return brokers[0] if brokers else None, tuple(sorted(lge, key=lambda p: p.pid))

    def _verify_lge(self, entries):
        if self._lge is None:
            if entries:
                raise RuntimeError('LGE_GROUP_CHANGED')
            return
        expected = {self._lge.parent.target.pid, self._lge.child.target.pid}
        if {entry.pid for entry in entries} != expected:
            raise RuntimeError('LGE_GROUP_CHANGED')
        self._lge.verify()

    def _verify_broker(self, entry, guard):
        if guard is None:
            if entry is not None:
                raise RuntimeError('BROKER_ALREADY_PRESENT')
            return None
        if (entry is None or guard.profile != self.profile
                or guard.owner_pid != self._owner_pid or guard.owner != self._owner
                or guard.path != self._paths[self.profile]):
            raise RuntimeError('BROKER_IDENTITY_MISMATCH')
        target = guard.verify()
        if (entry.pid != target.pid or entry.session_id != target.session_id
                or executable_key(entry.executable)
                != executable_key(target.executable)):
            raise RuntimeError('BROKER_IDENTITY_MISMATCH')
        return target

    def verify(self, guard: IdentityGuard | None = None) -> NativeIdentity | None:
        """Без guard — лише перед запуском; з guard — лише його брокер."""
        self._verify_owner()
        before = self._scan()
        self._verify_lge(before[1])
        target = self._verify_broker(before[0], guard)
        after = self._scan()
        if after != before:
            raise RuntimeError('COEXISTENCE_INVENTORY_CHANGED')
        self._verify_lge(after[1])
        if self._verify_broker(after[0], guard) != target:
            raise RuntimeError('BROKER_IDENTITY_MISMATCH')
        if self._scan() != after:
            raise RuntimeError('COEXISTENCE_INVENTORY_CHANGED')
        self._verify_owner()
        return target

    def matches_paths(self, paths):
        keys = {name: executable_key(path) for name, path in paths.items()}
        return keys == self._paths

    def worker_stamp(self, guard: IdentityGuard) -> tuple[int, int, int, int]:
        """Підтверджені PID та час створення, без передачі SID."""
        self.verify(guard)
        if self._lge is None:
            return 0, 0, 0, 0
        parent, child = self._lge.parent.target, self._lge.child.target
        return parent.pid, parent.created, child.pid, child.created
