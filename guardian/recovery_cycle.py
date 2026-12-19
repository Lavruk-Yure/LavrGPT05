"""Координація recovery одного брокерського профілю."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthMachine, AuthState, Observation
from guardian.guardian_config import Intent, executable_key
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.process_identity import IdentityGuard
from guardian.process_monitor import matching_processes

PROFILE = "IB_GATEWAY"


class RecoveryAdapter(Protocol):
    """Інтерфейс адаптера відновлення одного профілю."""

    def bind(self, pid: int) -> IdentityGuard:
        """Прив'язати ідентифікатор процесу."""
        ...

    def launched_here(self, guard: IdentityGuard) -> bool:
        """Перевірити належність запуску цьому Guardian."""
        ...

    def observe(self, guard: IdentityGuard) -> Observation:
        """Визначити поточний стан брокерського застосунку."""
        ...

    def submit(self, guard: IdentityGuard, store: CredentialStore) -> bool:
        """Виконати дозволену спробу авторизації."""
        ...


@dataclass(frozen=True)
class CycleResult:
    process: State | None
    auth: AuthState
    submitted: bool = False


class RecoveryCycle:
    """Серіалізований цикл одного брокерського профілю.

    Невизначений вхід блокує також наступний автоматичний запуск.
    Немає native CLI, worker, зупинення процесів чи збереження секретів.
    """

    def __init__(
        self,
        core: Guardian,
        adapter: RecoveryAdapter,
        store: CredentialStore,
        *,
        auth_timeout: float = 90,
        fence: AuthFence | None = None,
        profile: str = PROFILE,
        test_ready_exit: Callable[[IdentityGuard, Exception], bool] | None = None,
        test_ready_lge: Callable[
            [IdentityGuard, Exception | None], AuthState | None
        ] | None = None,
        test_ready_tws: Callable[[IdentityGuard], Observation] | None = None,
    ) -> None:
        if profile not in (PROFILE, "TWS"):
            raise ValueError("UNSUPPORTED_RECOVERY_PROFILE")
        if set(core.profiles) != {profile}:
            if profile == PROFILE:
                raise ValueError("SINGLE_GATEWAY_PROFILE_REQUIRED")
            raise ValueError("SINGLE_TWS_PROFILE_REQUIRED")
        if core.profiles[profile].name != profile:
            raise ValueError("RECOVERY_PROFILE_MISMATCH")
        if profile == "TWS" and fence is None:
            raise ValueError("TWS_FENCE_REQUIRED")
        if test_ready_tws is not None and (
            profile != "TWS" or not callable(test_ready_tws)
        ):
            raise ValueError("QUIET_TWS_PROFILE_REQUIRED")
        self.profile = profile
        self.core = core
        self.adapter = adapter
        self.store = store
        self.auth_timeout = auth_timeout
        self.fence = fence
        self.machine = AuthMachine(auth_timeout=auth_timeout)
        self.guard: IdentityGuard | None = None
        self._retired = set()
        self._pending = False
        self._blocked = False
        self._test_ready_exit = test_ready_exit
        self._ready_guard: IdentityGuard | None = None
        self._test_ready_lge = test_ready_lge
        self._test_lge_wait = False
        self._test_ready_tws = test_ready_tws
        self._quiet_guard: IdentityGuard | None = None

    def _verify(self, guard: IdentityGuard) -> None:
        target = guard.verify()
        profile = self.core.profiles[self.profile]
        if profile.executable is None:
            raise RuntimeError("PROFILE_PATH_REQUIRED")
        local, foreign = matching_processes(
            self.core.backend.snapshot(),
            profile.executable,
            self.core.session_id,
        )
        if foreign or len(local) != 1 or local[0].pid != target.pid:
            raise RuntimeError("TARGET_CHANGED")
        if (
            target.session_id != self.core.session_id
            or guard.profile != self.profile
            or executable_key(target.executable) != executable_key(profile.executable)
        ):
            raise RuntimeError("TARGET_CHANGED")
        guard.verify()

    def _retire(self) -> None:
        if self.guard is not None:
            self._retired.add(self.guard.target)
        self.guard = None
        self._ready_guard = None
        self._quiet_guard = None
        self._test_lge_wait = False
        self.machine = AuthMachine(auth_timeout=self.auth_timeout)

    def _operator(self, process: State | None = None) -> CycleResult:
        self._blocked = True
        return CycleResult(process, AuthState.OPERATOR_REQUIRED)

    def tick(self, *, authorize_submission: bool = False) -> CycleResult:
        if type(authorize_submission) is not bool:
            raise ValueError("INVALID_AUTH_PERMISSION")
        profile = self.core.profiles[self.profile]
        if not profile.enabled or self.core.intents[self.profile] == Intent.STOP:
            if self._pending:
                self._blocked = True
            return CycleResult(None, AuthState.STOP)
        if self._blocked:
            return CycleResult(None, AuthState.OPERATOR_REQUIRED)
        try:
            # Без fence збережено лише попередній модельний режим G05-20A.
            if self.fence is not None and self.fence.pending() != self._pending:
                return self._operator()
            # TEST_ONLY: під час формування LGE жодного core.tick або Submit.
            if self._test_lge_wait:
                guard = self.guard
                if (self._test_ready_lge is None or guard is None
                        or self._ready_guard is not guard or self._pending
                        or self.fence is None or self.fence.pending()
                        or self.core.intents[self.profile] != Intent.RUN):
                    return self._operator()
                status = self._test_ready_lge(guard, None)
                if status == AuthState.UNKNOWN:
                    return CycleResult(State.RUNNING, AuthState.UNKNOWN)
                # TEST_ONLY: quiet TWS не може повернути broker READY
                # лише на підставі Paper UI після переходу LGE.
                expected = (
                    AuthState.PAPER_UI_LAST_READY if self._quiet_guard is guard
                    else AuthState.READY
                )
                if status != expected:
                    return self._operator()
                self._test_lge_wait = False
                return CycleResult(State.RUNNING, expected)
            # Не дозволити core.tick запустити новий процес після
            # невизначеної авторизації попереднього процесу.
            if self._pending:
                if self.guard is None:
                    return self._operator()
                self._verify(self.guard)
                # Під час входу core не отримує можливості запустити EXE.
                process = State.RUNNING
            else:
                process = self.core.tick()[self.profile]
            if process in (State.UNKNOWN, State.CONFLICT):
                if self._pending:
                    return self._operator(process)
                auth = (
                    AuthState.BLOCKED
                    if process == State.CONFLICT
                    else AuthState.UNKNOWN
                )
                return CycleResult(process, auth)
            if process != State.RUNNING:
                if self._pending:
                    return self._operator(process)
                self._retire()
                return CycleResult(process, AuthState.STARTING)
            pid = self.core.runtime[self.profile].pid
            if pid is None:
                return self._operator(process)
            if self.guard is None:
                self.guard = self.adapter.bind(pid)
                if self.guard.target in self._retired:
                    return self._operator(process)
            guard = self.guard
            if guard.target.pid != pid:
                return self._operator(process)
            quiet_observer = (
                self._test_ready_tws if self._quiet_guard is guard else None
            )
            try:
                self._verify(guard)
                if quiet_observer is not None:
                    if self._pending or self.fence is None or self.fence.pending():
                        return self._operator(process)
                    observation = quiet_observer(guard)
                else:
                    observation = self.adapter.observe(guard)
                self._verify(guard)
                if self.core.intents[self.profile] != Intent.RUN:
                    if self._pending:
                        self._blocked = True
                    return CycleResult(process, AuthState.STOP)
                allowed = (
                    quiet_observer is None and authorize_submission
                    and self.adapter.launched_here(guard)
                )
            except (OSError, RuntimeError) as exc:
                # TEST_ONLY: тільки після READY,CLEAR — пасивне очікування LGE.
                if (self._test_ready_lge is not None
                        and self._ready_guard is guard and not self._pending
                        and self.fence is not None and not self.fence.pending()
                        and self.core.intents[self.profile] == Intent.RUN
                        and self._test_ready_lge(guard, exc) == AuthState.UNKNOWN):
                    self._test_lge_wait = True
                    return CycleResult(State.RUNNING, AuthState.UNKNOWN)
                # TEST_ONLY: лише пасивна помилка після підтвердженого READY.
                # Нова ітерація core сама перевірить inventory та missing_grace.
                if (self._test_ready_exit is not None
                        and self._ready_guard is guard and not self._pending
                        and self.fence is not None and not self.fence.pending()
                        and self.core.intents[self.profile] == Intent.RUN
                        and self._test_ready_exit(guard, exc) is True):
                    self._retire()
                    return CycleResult(None, AuthState.STARTING)
                raise
            if quiet_observer is not None:
                # Жодна тиха відповідь не проходить через state machine Submit.
                if self.fence is None or self.fence.pending():
                    return self._operator(process)
                if observation == Observation.PAPER_UI_AUTHENTICATED:
                    return CycleResult(process, AuthState.PAPER_UI_LAST_READY)
                if observation == Observation.UNKNOWN:
                    return CycleResult(process, AuthState.UNKNOWN)
                return self._operator(process)
            decision = self.machine.step(
                observation,
                now=self.core.clock(),
                run=True,
                credentials_present=self.store.has_credentials(self.profile),
                authorize_submission=allowed,
            )
            if decision.state in (AuthState.OPERATOR_REQUIRED, AuthState.BLOCKED):
                return self._operator(process)
            if decision.state == AuthState.READY:
                if self._pending and self.fence is not None:
                    self.fence.resolve_ready()
                self._pending = False
                self._ready_guard = guard if allowed else None
                if self._test_ready_tws is not None:
                    self._quiet_guard = guard
            if not decision.submit_once:
                return CycleResult(process, decision.state)
            self._pending = True
            self._verify(guard)
            if self.core.intents[self.profile] != Intent.RUN:
                return self._operator(process)
            if self.fence is not None:
                self.fence.arm()
            self._verify(guard)
            if self.core.intents[self.profile] != Intent.RUN:
                return self._operator(process)
            reported = self.adapter.submit(guard, self.store)
            self._verify(guard)
            self.machine.report_submission(reported=reported, now=self.core.clock())
            if not reported:
                return self._operator(process)
            return CycleResult(process, decision.state, submitted=True)
            # noinspection PyBroadException
        except Exception:  # noqa
            # Ніколи не виводити довільні повідомлення адаптера чи секрети.
            return self._operator()
