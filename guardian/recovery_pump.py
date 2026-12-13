"""G07-05B-01 TEST_ONLY: однопотоковий планувальник RecoveryCycle.

Не підключений до GUI або native-адаптерів. Керування тільки з потоку
власника. STOP не перериває вже розпочатий tick: для активних дій потрібен
окремий дозвіл у точці dispatch та обмежені за часом native workers.
"""

from concurrent.futures import Future, ThreadPoolExecutor
from threading import get_ident
from collections.abc import Callable

from guardian.recovery_cycle import CycleResult


class RecoveryPump:
    """Один tick у роботі, без черги; GUI зможе викликати pulse/poll."""

    def __init__(self, tick: Callable[[], CycleResult]):
        self._owner = get_ident()
        self._tick = tick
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

    def pulse(self):
        self._check_owner()
        if not self._running or self._closing or self.fault or self.busy:
            return False
        try:
            self._future = self._executor.submit(self._tick)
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
        if not self._closed:
            self._executor.shutdown(wait=False)
            self._closed = True
        return True
