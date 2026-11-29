"""guardian_core.py — незалежний state machine Guardian G01 TEST_ONLY.

Вхід: inventory + монотонний час + профіль/intent. Вихід: події та запит
start через ін'єктований backend. Немає broker calls або production wiring.
STOP забороняє запуск, але G01 не завершує процеси.
"""

from dataclasses import dataclass
from enum import StrEnum
from typing import Callable

from .guardian_config import Intent, IntentStore, Profile
from .process_monitor import ProcessBackend, matching_processes


class State(StrEnum):
    """Стан нагляду, не стан авторизації або готовності broker API."""

    DISABLED = "DISABLED"
    STOP_INTENT = "STOP_INTENT"
    MANUAL_WAIT = "MANUAL_WAIT"
    RUNNING = "RUNNING"
    CONFLICT = "CONFLICT"
    UNKNOWN = "UNKNOWN"
    MISSING_GRACE = "MISSING_GRACE"
    STARTING = "STARTING"
    BACKOFF = "BACKOFF"
    EXHAUSTED = "EXHAUSTED"


@dataclass
class Runtime:
    """Монотонні таймери та лічильники одного профілю."""

    state: State | None = None
    pid: int | None = None
    seen_running: bool = False
    missing_since: float | None = None
    running_since: float | None = None
    startup_until: float = 0
    retry_at: float = 0
    attempts: int = 0
    manual_pending: bool = False


class Guardian:
    """Виконує один серіалізований tick; зовнішній цикл не входить у G01."""

    def __init__(
        self, profiles: dict[str, Profile], store: IntentStore,
        backend: ProcessBackend, session_id: int,
        emit: Callable[..., None], clock: Callable[[], float],
    ) -> None:
        if session_id <= 0:
            raise ValueError("Interactive session required")
        self.profiles = profiles
        self.store = store
        self.backend = backend
        self.session_id = session_id
        self.emit = emit
        self.clock = clock
        self.intents = store.load()
        self.runtime = {name: Runtime() for name in profiles}

    def set_intent(self, name: str, intent: Intent) -> None:
        """Фіксує intent до дій; RUN також є явним ручним запитом запуску."""
        if not isinstance(intent, Intent):
            raise ValueError("Invalid intent")
        profile = self.profiles[name]
        if not profile.enabled:
            raise ValueError("Profile is disabled")
        updated = dict(self.intents, **{name: intent})
        self.store.save(updated)
        self.intents = updated
        runtime = self.runtime[name]
        runtime.manual_pending = intent == Intent.RUN
        runtime.missing_since = None
        if intent == Intent.RUN:
            runtime.attempts = 0
            runtime.retry_at = 0
        self.emit("INTENT_CHANGED", name, intent=intent.value)

    def _state(self, name: str, state: State, **details) -> None:
        """Журналює зміни стану без спаму на кожному tick."""
        runtime = self.runtime[name]
        if runtime.state != state:
            runtime.state = state
            self.emit("STATE_CHANGED", name, state=state.value, **details)

    def tick(self) -> dict[str, State]:
        """Спостерігає та відновлює тільки дозволені профілі."""
        now = self.clock()
        try:
            inventory = self.backend.snapshot()
        except Exception as exc:
            self.emit("INVENTORY_ERROR", "GUARDIAN", error=type(exc).__name__)
            inventory = None
        for name, profile in self.profiles.items():
            r = self.runtime[name]
            if not profile.enabled:
                self._state(name, State.DISABLED)
                continue
            if self.intents[name] == Intent.STOP:
                self._state(name, State.STOP_INTENT)
                continue
            if inventory is None:
                r.missing_since = None
                r.running_since = None
                self._state(name, State.UNKNOWN)
                continue
            assert profile.executable is not None
            try:
                local, foreign = matching_processes(
                    inventory, profile.executable, self.session_id
                )
            except (ValueError, TypeError, AttributeError):
                r.missing_since = None
                r.running_since = None
                self._state(name, State.UNKNOWN)
                continue
            if len(local) > 1 or foreign:
                r.missing_since = None
                r.running_since = None
                self._state(name, State.CONFLICT)
                continue
            if local:
                pid = local[0].pid
                if r.pid != pid or r.running_since is None:
                    r.running_since = now
                    self.emit("PROCESS_OBSERVED", name, pid=pid)
                r.pid = pid
                r.seen_running = True
                r.manual_pending = False
                r.missing_since = None
                r.startup_until = 0
                if now - r.running_since >= profile.stable_seconds:
                    r.attempts = 0
                    r.retry_at = 0
                self._state(name, State.RUNNING, pid=pid)
                continue
            if r.pid is not None:
                self.emit("PROCESS_LOST", name, pid=r.pid)
            r.pid = None
            r.running_since = None
            automatic = profile.auto_recover if r.seen_running else profile.auto_start
            if not automatic and not r.manual_pending:
                self._state(name, State.MANUAL_WAIT)
                continue
            if now < r.startup_until:
                self._state(name, State.STARTING)
                continue
            if r.missing_since is None:
                r.missing_since = now
            if now - r.missing_since < profile.missing_grace:
                self._state(name, State.MISSING_GRACE)
                continue
            if r.attempts >= profile.max_attempts:
                self._state(name, State.EXHAUSTED)
                continue
            if now < r.retry_at:
                self._state(name, State.BACKOFF)
                continue
            r.attempts += 1
            r.retry_at = now + min(
                profile.retry_cap, profile.retry_base * 2 ** (r.attempts - 1)
            )
            r.startup_until = now + profile.startup_grace
            self.emit("START_REQUEST", name, attempt=r.attempts)
            try:
                self.backend.start(profile.executable)
            except Exception as exc:
                r.startup_until = 0
                self.emit("START_ERROR", name, error=type(exc).__name__)
                self._state(name, State.BACKOFF)
            else:
                self._state(name, State.STARTING)
        return {
            name: r.state if r.state is not None else State.UNKNOWN
            for name, r in self.runtime.items()
        }
