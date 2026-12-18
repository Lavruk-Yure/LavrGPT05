"""G07-05B-05E TEST_ONLY: пасивний inventory поза потоком GUI."""

from concurrent.futures import Future, ThreadPoolExecutor
from time import monotonic


StatusRows = list[tuple[str, str, int | None, str | None]]
StatusSnapshot = tuple[StatusRows | None, str | None]
REFRESH_INTERVAL = 2.0


def read_status(backend_factory, observer, paths, port) -> StatusSnapshot:
    """Окремий backend без дозволу запуску, credentials або broker API."""
    backend = backend_factory([path for path in paths.values() if path])
    return observer(backend, paths, port), None


class GuiStatusRefresh:
    """Один пасивний запит у роботі; запити об'єднуються, черги немає."""

    def __init__(self, backend_factory, observer, paths, port, *, clock=monotonic):
        self._backend_factory = backend_factory
        self._observer = observer
        # У native Paper GUI шляхи незмінні протягом сеансу.
        self._paths = dict(paths)
        self._port = port
        self._clock = clock
        self._executor = ThreadPoolExecutor(max_workers=1,
                                            thread_name_prefix='status-test')
        self._future: Future[StatusSnapshot] | None = None
        self._requested = False
        self._next_due = 0.0
        self._closing = False
        self._closed = False

    def request(self):
        """Після зміни стану старий незавершений snapshot не актуальний."""
        if not self._closing:
            self._requested = True

    def advance(self) -> StatusSnapshot | None:
        """GUI тільки опитує завершені Future; ніколи не очікує I/O."""
        if self._closing:
            return None
        result = None
        future = self._future
        if future is not None:
            if not future.done():
                return None
            self._future = None
            if not self._requested:
                # noinspection PyBroadException
                try:
                    result = future.result()
                except Exception as exc:
                    # У GUI лише тип винятку, без тексту та старих PID.
                    result = None, type(exc).__name__
        now = self._clock()
        if self._requested or now >= self._next_due:
            self._requested = False
            self._next_due = now + REFRESH_INTERVAL
            try:
                self._future = self._executor.submit(
                    read_status, self._backend_factory, self._observer,
                    dict(self._paths), self._port,
                )
            except RuntimeError:
                result = None, 'STATUS_REFRESH_FAILED'
        return result

    def close(self):
        """Зупинити нові запити; дочекатися поточного без блокування GUI."""
        self._closing = True
        if self._future is not None and not self._future.done():
            return False
        self._future = None
        if not self._closed:
            self._executor.shutdown(wait=False)
            self._closed = True
        return True
