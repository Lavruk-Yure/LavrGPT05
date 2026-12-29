"""G07-05B-05H-03 TEST_ONLY. Passive observations, never action permissions."""
import argparse
import ntpath
import time
from dataclasses import dataclass
from enum import StrEnum

from guardian.guardian_config import executable_key
from guardian.lge_aux_test_only import classify, read_command
from guardian.lge_process_group import LgeGroupGuard
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.windows_backend import WindowsBackend


GROUP_TIMEOUT = 30.0


class State(StrEnum):
    AUXILIARY_ACTIVE = 'AUXILIARY_ACTIVE'
    ABSENT = 'ABSENT'
    STARTING = 'STARTING'
    PROCESS_READY = 'PROCESS_READY'
    DEGRADED = 'DEGRADED'
    RESTART_WAIT = 'RESTART_WAIT'
    LOST = 'LOST'
    CONFLICT = 'CONFLICT'
    UNKNOWN = 'UNKNOWN'


@dataclass(frozen=True)
class Observation:
    state: State
    # Ordered parent/child for a pair. No SID or credentials in diagnostics.
    members: tuple[tuple[int, int], ...] = ()
    replacement: bool = False
    reason: str = ''
    # Diagnostic snapshot only. Parent links can disappear during exit.
    pid_ppid: tuple[tuple[int, int | None], ...] = ()


class _ExtraProcesses(ValueError):
    def __init__(self, pids):
        super().__init__('EXTRA_LGE_PROCESSES')
        self.pids = sorted(pids)


class LgeMonitor:
    """One instance per monitored path. A new pair never proves restart intent."""

    def __init__(self, path, *, backend=None, api=None, clock=time.monotonic,
                 command_reader=read_command):
        self.command_reader = command_reader
        self.path = executable_key(path)
        self.name = ntpath.basename(self.path).casefold()
        if self.name != 'lge.exe':
            raise ValueError('LGE_EXE_REQUIRED')
        self.backend = WindowsBackend([path]) if backend is None else backend
        if self.path not in self.backend.paths:
            raise ValueError('LGE_NOT_MONITORED')
        self.api = WindowsIdentityAPI() if api is None else api
        self.clock = clock
        self._pair: tuple[tuple[int, int], ...] = ()
        self._single = None
        self._missing = None

    def inventory_pids(self):
        b = self.backend
        if b.session_provider() != b.session_id:
            raise OSError('SESSION_CHANGED')
        pids = set()
        for item in b.snapshot():
            if ntpath.basename(item.executable).casefold() != self.name:
                continue
            if (item.pid <= 0 or item.pid in pids or item.session_id != b.session_id
                    or executable_key(item.executable) != self.path):
                raise ValueError('LGE_CONFLICT')
            pids.add(item.pid)
        return pids

    def _inventory(self):
        pids = self.inventory_pids()
        if len(pids) > 2:
            raise _ExtraProcesses(pids)
        return pids

    def _sample(self):
        pids = self._inventory()
        members = ()
        guard = None
        if len(pids) == 2:
            guard = LgeGroupGuard(self.backend, self.path, api=self.api)
            members = (guard.parent.target, guard.child.target)
            # A surviving GUI child and its helper cannot become the main pair.
            if len(self._pair) == 2:
                _, previous_child = self._pair
                parent = guard.parent.target
                if (parent.pid, parent.created) == previous_child:
                    raise ValueError('LGE_GROUP_INVALID')
        elif pids:
            guard = IdentityGuard(self.api, 'LGE', self.path, next(iter(pids)))
            members = (guard.verify(),)
        if any(m.session_id != self.backend.session_id for m in members):
            raise ValueError('FOREIGN_SESSION')
        if {m.pid for m in members} != pids or self.inventory_pids() != pids:
            raise OSError('UNSTABLE_INVENTORY')
        if guard is not None:
            guard.verify()
        return tuple((m.pid, m.created) for m in members)

    def poll(self):
        try:
            members = self._sample()
        except (OSError, RuntimeError, ValueError) as exc:
            # Require continuous evidence for both timers. Retain last pair.
            self._single = self._missing = None
            if isinstance(exc, _ExtraProcesses):
                try:
                    links = dict(self.backend.api.parent_pids())
                except (OSError, RuntimeError, ValueError):
                    links = {}
                diagnostic = tuple((pid, links.get(pid)) for pid in exc.pids)
                try:
                    kind = classify(
                        self, self._pair, exc.pids, links, self.command_reader,
                    )
                except (OSError, RuntimeError, ValueError, AttributeError):
                    kind = None
                if kind:
                    return Observation(
                        State.AUXILIARY_ACTIVE, self._pair, reason=kind,
                        pid_ppid=diagnostic,
                    )
                return Observation(
                    State.CONFLICT, reason='EXTRA_LGE_PROCESSES',
                    pid_ppid=diagnostic,
                )
            if isinstance(exc, OSError) or str(exc).endswith('_CHANGED'):
                code = ('UNSTABLE_INVENTORY' if str(exc) == 'UNSTABLE_INVENTORY'
                        else 'READ_OR_CHANGE')
                return Observation(State.UNKNOWN, reason=code)
            known = {
                'LGE_CONFLICT', 'LGE_GROUP_INVALID', 'LGE_PARENT_LINK_INVALID',
                'LGE_PARENT_CREATION_INVALID', 'FOREIGN_USER', 'FOREIGN_SESSION',
                'TARGET_PATH_MISMATCH', 'IDENTITY_INVALID',
            }
            code = str(exc) if str(exc) in known else 'CHECK_FAILED'
            return Observation(State.CONFLICT, reason=code)

        now = self.clock()
        if not members:
            self._single = None
            if not self._pair:
                return Observation(State.ABSENT)
            if self._missing is None:
                self._missing = now
            state = State.RESTART_WAIT if now - self._missing < 10 else State.LOST
            return Observation(state)

        self._missing = None
        if len(members) == 1:
            if self._single is None or self._single[0] != members:
                self._single = (members, now)
            partial = (members[0] in self._pair
                       or now - self._single[1] >= GROUP_TIMEOUT)
            return Observation(State.DEGRADED if partial else State.STARTING, members)

        changed = bool(self._pair and members != self._pair)
        self._pair = members
        self._single = None
        return Observation(State.PROCESS_READY, members, changed)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lge-path', required=True)
    parser.add_argument('--watch', action='store_true')
    args = parser.parse_args()
    monitor = LgeMonitor(args.lge_path)
    previous = None
    try:
        while True:
            result = monitor.poll()
            if result != previous:
                stamp = time.strftime('%H:%M:%S')
                detail = f' reason={result.reason}' if result.reason else ''
                if result.pid_ppid:
                    detail += f' pid_ppid={result.pid_ppid}'
                print(f'{stamp} TEST_ONLY {result.state} members={result.members} '
                      f'replacement={result.replacement}{detail}', flush=True)
                previous = result
            if not args.watch:
                break
            time.sleep(1)
    except KeyboardInterrupt:
        return


if __name__ == '__main__':
    main()
