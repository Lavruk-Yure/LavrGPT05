"""G07-05B-04 TEST_ONLY: керування RecoveryPump з потоку GUI.

Фабрика сесії обов'язкова. Немає нативних I/O за замовчуванням.
"""

from collections.abc import Callable
from contextlib import AbstractContextManager

from guardian.auth_state_machine import AuthState
from guardian.guardian_core import State
from guardian.guardian_credentials import CredentialStore
from guardian.gui_session import BROKERS, GuiSession
from guardian.recovery_cycle import CycleResult
from guardian.recovery_permission import RecoveryPermission
from guardian.recovery_pump import RecoveryPump


RecoverySession = AbstractContextManager[Callable[[], CycleResult]]
RecoveryFactory = Callable[
    [str, dict[str, str | None], CredentialStore, RecoveryPermission, object],
    RecoverySession,
]


class GuiRecovery:
    """Один RUN, одна сесія, новий RUN лише після завершення попередньої."""

    def __init__(self, session: GuiSession, factory: RecoveryFactory):
        if not callable(factory):
            raise ValueError('SESSION_FACTORY_REQUIRED')
        self.session = session
        self.factory = factory
        self.profile: str | None = None
        self.pump: RecoveryPump | None = None
        self.permission: RecoveryPermission | None = None
        self.worker_store: CredentialStore | None = None
        self.draining = False
        self.exiting = False
        self.blocked = False
        self.close_fault = False
        self.states = dict.fromkeys(BROKERS, 'STOP')

    @property
    def can_run(self):
        return self.pump is None and not self.blocked and not self.exiting

    @property
    def exit_ready(self):
        return self.exiting and self.pump is None and not self.close_fault

    def status(self, profile):
        return self.states.get(profile, 'NOT_INTEGRATED')

    def run(self, profile: str, paths: dict[str, str | None]):
        if profile not in BROKERS or not self.can_run:
            raise ValueError('RECOVERY_RUN_BLOCKED')
        self.session.request_run(profile, paths)
        store = CredentialStore()
        permission = RecoveryPermission()
        try:
            # Окремий RAM-буфер worker: STOP не чекає його borrow().
            with self.session.store.borrow(profile) as (user, password):
                store.put(profile, bytearray(user), bytearray(password))
            lease = permission.enable()
            if lease is None:
                raise RuntimeError('RECOVERY_PERMISSION_REQUIRED')
            snapshot = dict(paths)

            def open_session() -> RecoverySession:
                return self.factory(profile, snapshot, store, permission, lease)

            pump = RecoveryPump(session_factory=open_session)
            if not pump.enable():
                pump.close()
                raise RuntimeError('RECOVERY_PUMP_ENABLE_FAILED')
        except (ValueError, TypeError, RuntimeError, LookupError, OSError):
            permission.stop()
            store.close()
            self.session.stop(profile)
            raise
        self.profile = profile
        self.worker_store = store
        self.permission = permission
        self.pump = pump
        self.states[profile] = 'WAIT_TICK'

    def stop(self, profile):
        if profile != self.profile or self.pump is None:
            self.session.stop(profile)
            return
        self._begin_stop()

    def _begin_stop(self):
        if self.pump is None or self.draining:
            return
        if self.permission is None or self.profile is None:
            raise RuntimeError('RECOVERY_SESSION_INCOMPLETE')
        self.permission.stop()
        self.pump.stop()
        self.session.stop(self.profile)
        self.draining = True
        if not self.blocked:
            self.states[self.profile] = 'DRAINING'

    def begin_exit(self):
        if not self.exiting:
            self.exiting = True
            self._begin_stop()
            self.session.reset()

    def _latch(self):
        self.blocked = True
        if self.profile is not None:
            self.states[self.profile] = 'OPERATOR_REQUIRED'
        self._begin_stop()

    def advance(self):
        """Виклик таймером GUI; не чекає Future або нативного виклику."""
        pump, permission, profile = self.pump, self.permission, self.profile
        if pump is None or permission is None or profile is None:
            return
        if not self.draining:
            result = pump.poll()
            if result is not None:
                process = result.process.value if result.process else '—'
                self.states[profile] = f'{process} / {result.auth.value}'
                if (result.auth in (AuthState.OPERATOR_REQUIRED, AuthState.BLOCKED)
                        or result.process == State.EXHAUSTED):
                    self._latch()
            if pump.fault or permission.fault:
                self._latch()
            if not self.draining:
                pump.pulse()
                if pump.fault:
                    self._latch()
        if self.draining:
            closed = pump.close()
            if pump.fault or permission.fault:
                self._latch()
            if closed or pump.close_fault:
                # close() тут уже підтвердив завершення tick та cleanup future.
                if self.worker_store is not None:
                    self.worker_store.close()
                self.worker_store = None
                self.close_fault = pump.close_fault
                if self.close_fault:
                    self.blocked = True
                    self.states[profile] = 'CLOSE_FAULT'
                elif not self.blocked:
                    self.states[profile] = 'STOP'
                self.pump = None
                self.permission = None
                self.profile = None
                self.draining = False
