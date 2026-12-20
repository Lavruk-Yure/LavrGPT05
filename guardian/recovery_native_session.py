"""G07-05B-03D3 TEST_ONLY: композиція постійного Paper recovery.

Немає CLI або GUI wiring. Зовнішні I/O делегати обов'язкові.
Усі операції fence виконуються в його робочому потоці.
"""

import ntpath
import os
import subprocess
import time
from typing import TYPE_CHECKING

from guardian import active_auth_executor as gateway_auth
from guardian import tws_active_recovery as tws_auth
from guardian.LGE_Guardian import DEFAULT_GATEWAY, DEFAULT_LGE
from guardian.auth_state_machine import Observation
from guardian.guardian_config import executable_key
from guardian.jab_ready_probe import port_snapshot
from guardian.process_identity import IdentityGuard, NativeIdentity
from guardian.native_recovery import (
    EMPTY_PORTS, WORKER_TIMEOUT, NativeRecoveryAdapter, diagnostic_fields,
    verify_target,
)
from guardian.recovery_native_gate import NativeDispatchGate
from guardian.recovery_worker_context import command_context
from guardian.tws_native_recovery import NativeTwsRecoveryAdapter
from guardian.windows_backend import WindowsBackend
from guardian.worker_ipc import wipe

if TYPE_CHECKING:
    from guardian.recovery_coexistence import BrokerCoexistence

GATEWAY = 'IB_GATEWAY'
TWS = 'TWS'
NAMES = {GATEWAY: 'ibgateway.exe', TWS: 'tws.exe', 'LGE': 'lge.exe'}
# TEST_ONLY: active worker + окремий READY probe + запас на tick.
AUTH_TIMEOUT = (
    max(gateway_auth.TIMEOUT, tws_auth.TEST_WORKER_TIMEOUT) + WORKER_TIMEOUT + 60
)


class PersistentBackend(WindowsBackend):
    """Повторні запуски, зі старою isolation або TEST_ONLY coexistence."""

    def __init__(self, profile, paths, fence, gate, store, *, api, session_provider,
                 identity_api=None, test_coexistence=False):
        self.profile = profile
        self.path = paths[profile]
        self.fence = fence
        self.store = store
        self.gate = gate
        self._profile_paths = dict(paths)
        self._identity_api = identity_api
        self.test_coexistence = test_coexistence
        self.context: BrokerCoexistence | None = None
        super().__init__(
            [*paths.values(), DEFAULT_GATEWAY, DEFAULT_LGE],
            launch_paths=[self.path], api=api, session_provider=session_provider,
            launcher=self._dispatch_launch,
        )

    def start(self, executable):
        if executable_key(executable) != executable_key(self.path):
            raise RuntimeError('PROFILE_PATH_MISMATCH')
        if self.test_coexistence:
            if self.fence.pending():
                raise RuntimeError('LAUNCH_NOT_PERMITTED')
            self.refresh_context()
        self._check_launch_context()
        super().start(executable)

    def refresh_context(self):
        if (not self.test_coexistence or self.fence.pending()
                or self.session_provider() != self.session_id):
            raise RuntimeError('CONTEXT_REFRESH_DENIED')
        # Lazy import: coexistence використовує константи цього модуля.
        from guardian.recovery_coexistence import BrokerCoexistence

        self.context = BrokerCoexistence(
            self.profile, self._profile_paths, api=self.api,
            identity_api=self._identity_api, session_provider=self.session_provider,
        )

    def verify_context(self, guard=None):
        if self.context is None:
            raise RuntimeError('COEXISTENCE_CONTEXT_REQUIRED')
        return self.context.verify(guard)

    def worker_args(self, guard):
        if self.context is None:
            raise RuntimeError('COEXISTENCE_CONTEXT_REQUIRED')
        return command_context(self.context, guard, self._profile_paths)

    def _check_launch_context(self):
        if self.session_provider() != self.session_id:
            raise RuntimeError('SESSION_CHANGED')
        if self.fence.pending() or not self.store.has_credentials(self.profile):
            raise RuntimeError('LAUNCH_NOT_PERMITTED')
        if self.test_coexistence:
            self.verify_context()
        elif self.snapshot():
            raise RuntimeError('ISOLATION_REQUIRED')
        if self.profile == GATEWAY and any(
            self.api.listener_pids(port) for port in (4001, 4002)
        ):
            raise RuntimeError('PORT_CONFLICT')

    def _dispatch_launch(self, args, *, cwd, shell):
        # WindowsBackend перевіряє власний basename; тут — усі профілі.
        self._check_launch_context()
        return self.gate.launch(args, cwd=cwd, shell=shell,
                                verify=self._check_launch_context)


class PersistentBrokerAdapter:
    """Чинні observe/identity та IPC-протоколи; один claim у спільному gate."""

    def __init__(self, backend, paths, fence, gate, *, identity_api, runner,
                 login_ready, clock=time.monotonic):
        self.backend = backend
        self.profile = backend.profile
        self.path = paths[self.profile]
        self.paths = dict(paths)
        self.fence = fence
        self.gate = gate
        self.clock = clock
        self.login_ready = login_ready
        self._login_target = None
        self._ready_target: NativeIdentity | None = None
        self.ready_lge_members: tuple[NativeIdentity, ...] | None = None
        self._bound_guard: IdentityGuard | None = None
        self._runner = runner
        self._check_fence()
        adapter = NativeRecoveryAdapter if self.profile == GATEWAY else (
            NativeTwsRecoveryAdapter
        )
        # JAB-адаптери мають локальний inventory одного брокера. Повний
        # inventory контролюється окремо до та після кожного виклику.
        scoped = backend
        if backend.test_coexistence:
            scoped = WindowsBackend([self.path], api=backend.api,
                                    session_provider=backend.session_provider)
            runner = self._run_observation
        self.base = adapter(scoped, self.path, fence, api=identity_api, runner=runner)

    def _verify_target(self, guard):
        if self.backend.test_coexistence:
            self.backend.verify_context(guard)
        return verify_target(self.base.backend, guard, self.path)

    def _run_observation(self, command):
        guard = self._bound_guard
        if guard is None:
            raise RuntimeError('BROKER_GUARD_REQUIRED')
        self._verify_target(guard)
        result = self._runner([*command, *self.backend.worker_args(guard)])
        self._verify_target(guard)
        return result

    def _check_fence(self):
        expected = (gateway_auth.fence_directory() / 'auth_fence.sqlite3'
                    if self.profile == GATEWAY else tws_auth.fence_path())
        if self.fence.path.resolve() != expected.resolve():
            raise RuntimeError('PROFILE_FENCE_PATH_MISMATCH')
        self.fence.pending()

    def bind(self, pid):
        if self.backend.test_coexistence and self.backend.context is None:
            self.backend.refresh_context()
        guard = self.base.bind(pid)
        self._verify_target(guard)
        self._bound_guard = guard
        self._ready_target = None
        self.ready_lge_members = None
        return guard

    def launched_here(self, guard):
        self._verify_target(guard)
        self.base.backend.children = self.backend.children
        result = self.base.launched_here(guard)
        self._verify_target(guard)
        return result

    def observe(self, guard):
        # Після READY та CLEAR наступне пасивне спостереження — нова
        # транзакція: LGE може штатно запуститися або завершитися.
        if (self.backend.test_coexistence and self._ready_target == guard.target
                and not self.fence.pending()):
            self.backend.refresh_context()
        target = self._verify_target(guard)
        # Після нового власного запуску чекаємо появи форми, не блокуючи tick.
        # Після dispatch або READY більше не вимагаємо старого Login HWND.
        if (target != self._login_target and not self.fence.pending()
                and self.launched_here(guard)):
            if self.profile == GATEWAY:
                ports = port_snapshot(self.backend, target.pid)
                if ports != EMPTY_PORTS:
                    raise RuntimeError('STARTUP_PORT_CONFLICT')
            if not self.login_ready(target.pid):
                self._verify_target(guard)
                return Observation.STARTING
            self._verify_target(guard)
            self._login_target = target
        result = self.base.observe(guard)
        self._verify_target(guard)
        if result == Observation.CONNECTED:
            self._ready_target = target
            context = self.backend.context
            # Остання успішно перевірена група, не результат невдалого refresh.
            self.ready_lge_members = (
                context.lge_members
                if self.backend.test_coexistence and context is not None
                else None
            )
        return result

    def observe_quiet_tws(self, guard):
        """Тільки після повного READY для тієї ж ідентичності, без Submit."""
        if (self.profile != TWS or not self.backend.test_coexistence
                or not isinstance(self.base, NativeTwsRecoveryAdapter)
                or self._bound_guard is not guard
                or self._ready_target != guard.target or self.fence.pending()):
            raise RuntimeError('QUIET_TWS_READY_REQUIRED')
        self.backend.refresh_context()
        self._verify_target(guard)
        result = self.base.observe(guard, quiet=True)
        self._verify_target(guard)
        if self.fence.pending():
            raise RuntimeError('QUIET_TWS_READY_REQUIRED')
        if result == Observation.PAPER_UI_AUTHENTICATED:
            context = self.backend.context
            if context is None:
                raise RuntimeError('COEXISTENCE_CONTEXT_REQUIRED')
            # Запам'ятовуємо лише успішно перевірену групу того самого TWS.
            self.ready_lge_members = context.lge_members
        return result

    @staticmethod
    def _exit_error_code(exc):
        # Не виводимо довільний текст винятків, шляхів чи UI-даних.
        if isinstance(exc, (OSError, RuntimeError)) and str(exc) in {
            'PROCESS_NOT_ALIVE', 'IDENTITY_QUERY_FAILED', 'TARGET_CHANGED',
            'TARGET_ABSENT_OR_AMBIGUOUS', 'BROKER_IDENTITY_MISMATCH',
            'COEXISTENCE_INVENTORY_CHANGED', 'JAB_WORKER_FAILED',
        }:
            return str(exc)
        if isinstance(exc, PermissionError) and getattr(exc, 'winerror', None) == 5:
            # ERROR_ACCESS_DENIED також можливий під час завершення процесу.
            # Це лише привід перевірити Popen, а НЕ доказ завершення.
            return 'WIN32_ACCESS_DENIED'
        if isinstance(exc, OSError) and getattr(exc, 'winerror', None) in (6, 87, 1168):
            return 'WIN32_PROCESS_QUERY_FAILED'
        return None

    @staticmethod
    def _winerror(exc):
        value = getattr(exc, 'winerror', None)
        return value if type(value) is int else '-'

    def confirm_ready_exit(self, guard, exc, *, quiet_tws=False):
        """TEST_ONLY: доказ завершення власного процесу після READY, без I/O дій."""
        code = self._exit_error_code(exc)
        pid = guard.target.pid
        print(f'READY_LOSS_PROBE; PROFILE={self.profile}; PID={pid}; '
              f'CODE={code or type(exc).__name__}; WINERROR={self._winerror(exc)}',
              flush=True)
        if self.backend.test_coexistence:
            print(f'READY_PROBE_DIAG; PROFILE={self.profile}; PID={pid}; '
                  f'{diagnostic_fields(exc)}', flush=True)

        def denied(reason):
            print(f'READY_EXIT_DENIED; PROFILE={self.profile}; PID={pid}; '
                  f'REASON={reason}', flush=True)
            return False

        if code is None:
            return denied('UNCLASSIFIED_ERROR')
        if (not self.backend.test_coexistence or self._bound_guard is not guard
                or self._ready_target != guard.target
                or guard.owner_pid != os.getpid() or self.fence.pending()):
            return denied('READY_OWNERSHIP_REQUIRED')
        phase = 'FENCE'
        try:
            self._check_fence()
            children = [child for child in self.backend.children
                        if child.pid == pid
                        and executable_key(child.args[0]) == executable_key(self.path)]
            if len(children) != 1:
                return denied('OWN_CHILD_REQUIRED')
            owned = children[0]
            # G07-05B-05D-17 / 05G-21-01 TEST_ONLY: пасивний Gateway або
            # quiet TWS worker після READY допускає очікування власного handle.
            # Зміст діагностики не є доказом завершення процесу.
            wait_worker = (
                code == 'JAB_WORKER_FAILED'
                and (self.profile == GATEWAY or (self.profile == TWS and quiet_tws))
            )
            phase = 'CHILD_POLL'
            if owned.poll() is None and (
                code == 'WIN32_ACCESS_DENIED' or wait_worker
            ):
                if wait_worker:
                    print(f'READY_EXIT_WAIT; PROFILE={self.profile}; PID={pid}; '
                          'SOURCE=JAB_WORKER_FAILED; TIMEOUT=1.0',
                          flush=True)
                # TerminateProcess може ще завершуватися. Чекаємо лише
                # на збережений handle власного Popen, максимум одну секунду.
                try:
                    phase = 'CHILD_WAIT'
                    owned.wait(timeout=1.0)
                except subprocess.TimeoutExpired:
                    return denied('CHILD_STILL_RUNNING')
            phase = 'CHILD_EXIT'
            if type(owned.poll()) is not int:
                return denied('CHILD_EXIT_UNCONFIRMED')
            # Потрібен повний актуальний inventory: жодного брокера,
            # та сама група LGE, той самий owner. Не ігноруємо access denied.
            context = self.backend.context
            for attempt in range(2):
                try:
                    phase = 'CONTEXT_BEFORE'
                    self.backend.verify_context()
                    phase = 'OWNER'
                    if guard.api.read(guard.owner_pid) != guard.owner:
                        return denied('OWNER_CHILD_OR_FENCE_CHANGED')
                    phase = 'CHILD_RECHECK'
                    if type(owned.poll()) is not int or self.fence.pending():
                        return denied('OWNER_CHILD_OR_FENCE_CHANGED')
                    phase = 'CONTEXT_AFTER'
                    self.backend.verify_context()
                    break
                except PermissionError as error:
                    # G54: повторюємо весь доказ після збою snapshot рівно раз.
                    if (attempt or self.profile != TWS or not quiet_tws
                            or phase not in ('CONTEXT_BEFORE', 'CONTEXT_AFTER')
                            or self._winerror(error) != 31 or context is None
                            or vars(error).get('_inventory_context') != id(context)):
                        raise
                    print(f'READY_EXIT_RECHECK; PROFILE=TWS; PID={pid}; '
                          f'PHASE={phase}; WINERROR=31; NO_ACTIVE_ACTION',
                          flush=True)
                    phase = 'RECHECK_GUARD'
                    self._check_fence()
                    if (self.backend.context is not context
                            or self._bound_guard is not guard
                            or self._ready_target != guard.target
                            or guard.owner_pid != os.getpid()
                            or guard.api.read(guard.owner_pid) != guard.owner
                            or type(owned.poll()) is not int or self.fence.pending()):
                        return denied('OWNER_CHILD_OR_FENCE_CHANGED')
        except (OSError, RuntimeError) as probe_exc:
            probe_code = self._exit_error_code(probe_exc) or type(probe_exc).__name__
            print(f'READY_EXIT_CHECK_FAILED; PROFILE={self.profile}; PID={pid}; '
                  f'CODE={probe_code}; WINERROR={self._winerror(probe_exc)}',
                  flush=True)
            print(f'READY_EXIT_DIAG; PROFILE={self.profile}; PID={pid}; '
                  f'PHASE={phase}; {diagnostic_fields(probe_exc)}', flush=True)
            return denied('EXIT_PROOF_FAILED')
        print(f'READY_EXIT_CONFIRMED; PROFILE={self.profile}; OLD_PID={pid}; '
              'FENCE_PENDING=False; NO_ACTION_THIS_TICK', flush=True)
        return True

    def _verify_submission(self, guard):
        self._check_fence()
        if guard.profile != self.profile or guard.owner_pid != os.getpid():
            raise RuntimeError('OWNER_OR_PROFILE_CHANGED')
        target = self._verify_target(guard)
        if not self.launched_here(guard) or not self.fence.pending():
            raise RuntimeError('SUBMISSION_NOT_OWNED')
        if self.profile == GATEWAY and port_snapshot(
            self.backend, target.pid
        ) != EMPTY_PORTS:
            raise RuntimeError('PORT_CONFLICT')
        return target

    def submit(self, guard, store):
        self._verify_submission(guard)
        extended_tws = self.profile == TWS and self.backend.test_coexistence
        if self.profile == GATEWAY:
            frame = gateway_auth.make_active_frame(store)
            timeout = gateway_auth.TIMEOUT

            def base_command(handle):
                return gateway_auth.active_command(
                    handle, guard, self.path, self.paths['LGE'], self.fence.path,
                )
        else:
            frame = tws_auth.make_frame(store)
            timeout = tws_auth.TEST_WORKER_TIMEOUT if extended_tws else tws_auth.TIMEOUT

            def base_command(handle):
                return tws_auth.worker_command(
                    handle, guard, self.path, self.paths[GATEWAY], self.paths['LGE'],
                )

        def command(handle):
            self._verify_submission(guard)
            command_args = base_command(handle)
            if self.backend.test_coexistence:
                command_args.extend(self.backend.worker_args(guard))
            if extended_tws:
                command_args.extend([
                    tws_auth.TEST_SUBMIT_DEADLINE_FLAG,
                    str(deadline - tws_auth.TIMEOUT),
                ])
            return command_args

        handed_off = False
        try:
            self._verify_submission(guard)
            deadline = self.clock() + timeout
            # Gate відповідає за claim та очищення при відмові dispatch.
            handed_off = True
            result = self.gate.exchange(frame, command, deadline)
            self._verify_target(guard)
            return type(result) is int and result == 0 and self.fence.pending()
        finally:
            if not handed_off:
                wipe(frame)


def build_native_pair(profile, paths, fence, store, permission, lease, *,
                      api, identity_api, session_provider, launcher, exchange,
                      runner, login_ready, clock=time.monotonic,
                      test_coexistence=False):
    """TEST_ONLY: вимагає ін'єкцій; не створює fence і не запускає цикл."""
    if type(test_coexistence) is not bool:
        raise ValueError('INVALID_COEXISTENCE_MODE')
    if profile not in (GATEWAY, TWS) or set(paths) != set(NAMES):
        raise ValueError('BROKER_PROFILE_REQUIRED')
    if any(ntpath.basename(path).casefold() != NAMES[name]
           for name, path in paths.items()):
        raise ValueError('PROFILE_PATH_MISMATCH')
    if any(value is None for value in (api, identity_api, lease)) or not all(
        callable(value) for value in (session_provider, launcher, exchange,
                                      runner, login_ready, clock)
    ):
        raise ValueError('EXPLICIT_IO_REQUIRED')
    gate = NativeDispatchGate(permission, lease, fence,
                              launcher=launcher, exchange=exchange)
    backend = PersistentBackend(profile, paths, fence, gate, store,
                                api=api, session_provider=session_provider,
                                identity_api=identity_api,
                                test_coexistence=test_coexistence)
    adapter = PersistentBrokerAdapter(
        backend, paths, fence, gate, identity_api=identity_api, runner=runner,
        login_ready=login_ready, clock=clock,
    )
    return backend, adapter
