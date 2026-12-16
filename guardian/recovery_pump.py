"""G07-05B-01 TEST_ONLY: однопотоковий планувальник RecoveryCycle.

Не підключений до GUI або native-адаптерів. Керування тільки з потоку
власника. STOP не перериває вже розпочатий tick: для активних дій потрібен
окремий дозвіл у точці dispatch та обмежені за часом native workers.
"""

from concurrent.futures import Future, ThreadPoolExecutor
from threading import get_ident
from collections.abc import Callable
from contextlib import AbstractContextManager, ExitStack

from guardian.recovery_cycle import CycleResult


class RecoveryPump:
    """Один tick у роботі, без черги; GUI зможе викликати pulse/poll."""

    def __init__(
        self, tick: Callable[[], CycleResult] | None = None, *,
        session_factory: Callable[[], AbstractContextManager[
            Callable[[], CycleResult]]] | None = None,
    ):
        # G07-05B-03A TEST_ONLY: SQLite/lock відкриває та закриває worker.
        if (tick is None) == (session_factory is None):
            raise ValueError('EXACTLY_ONE_TICK_SOURCE_REQUIRED')
        self._owner = get_ident()
        self._tick = tick
        self._session_factory = session_factory
        self._session_stack: ExitStack | None = None
        self._session_tick: Callable[[], CycleResult] | None = None
        self._cleanup_future: Future[None] | None = None
        self._started = False
        self.close_fault = False
        self._executor = ThreadPoolExecutor(max_workers=1,
                                            thread_name_prefix='recovery-test')
        self._future: Future[CycleResult] | None = None
        self._discard = False
        self._running = False
        self._closing = False
        self._closed = False
        self.fault = False

    def _check_owner(self):
        if get_ident() != self._owner:
            raise RuntimeError('PUMP_OWNER_REQUIRED')

    @property
    def busy(self):
        self._check_owner()
        # Навіть завершений, але ще не отриманий результат займає слот.
        return self._future is not None

    def enable(self):
        self._check_owner()
        if self._closing or self.fault or self.busy:
            return False
        self._running = True
        return True

    def _worker_tick(self) -> CycleResult:
        if self._session_factory is None:
            if self._tick is None:
                raise RuntimeError('TICK_UNAVAILABLE')
            return self._tick()
        if self._session_stack is None:
            # ExitStack існує лише у worker; не перестворюємо fence на tick.
            # ExitStack реалізує __exit__; PyCharm помилково вважає його abstract.
            # noinspection PyAbstractClass
            stack = ExitStack()
            with stack:
                tick = stack.enter_context(self._session_factory())
                if not callable(tick):
                    raise TypeError('INVALID_SESSION_TICK')
                self._session_tick = tick
                self._session_stack = stack.pop_all()
        if self._session_tick is None:
            raise RuntimeError('SESSION_TICK_UNAVAILABLE')
        return self._session_tick()

    def _worker_close(self):
        stack = self._session_stack
        self._session_stack = None
        self._session_tick = None
        if stack is not None:
            stack.close()

    def pulse(self):
        self._check_owner()
        if not self._running or self._closing or self.fault or self.busy:
            return False
        try:
            self._future = self._executor.submit(self._worker_tick)
            self._started = True
        except RuntimeError:
            self.fault = True
            self._running = False
            return False
        return True

    def poll(self):
        self._check_owner()
        future = self._future
        if future is None or not future.done():
            return None
        self._future = None
        discard, self._discard = self._discard, False
        # noinspection PyBroadException
        try:
            result = future.result()
            if not isinstance(result, CycleResult):
                raise TypeError('INVALID_CYCLE_RESULT')
        except Exception:  # noqa: не переносити довільні дані винятку в GUI
            self.fault = True
            self._running = False
            return None
        return None if discard else result

    def stop(self):
        self._check_owner()
        self._running = False
        if self.busy:
            self._discard = True

    def close(self):
        """Не блокує GUI; False означає, що завершення ще не підтверджено."""
        self._check_owner()
        self._closing = True
        self.stop()
        self.poll()
        if self.busy:
            return False
        if self._closed:
            return not self.close_fault
        if self._session_factory is not None and self._started:
            if self._cleanup_future is None:
                try:
                    self._cleanup_future = self._executor.submit(self._worker_close)
                except RuntimeError:
                    self.close_fault = True
            future = self._cleanup_future
            if future is not None:
                if not future.done():
                    return False
                # noinspection PyBroadException
                try:
                    future.result()
                except BaseException:  # noqa: не оголошувати Exit успішним
                    self.close_fault = True
        self._executor.shutdown(wait=False)
        self._closed = True
        self.fault = self.fault or self.close_fault
        return not self.close_fault
