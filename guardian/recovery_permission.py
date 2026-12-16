"""G07-05B-02 TEST_ONLY: відкличний дозвіл на dispatch активної дії.

Точка лінеаризації — резервування слота під коротким lock. STOP відкликає
дозвіл на нові dispatch, але не скасовує вже зарезервовану дію. Нативні
виклики та передача дозволу в дочірні workers ще не інтегровані.
"""

from collections.abc import Callable
from threading import Lock, get_ident


class ActionDenied(RuntimeError):
    """Дію не допущено до dispatch."""


class RecoveryPermission:
    """Один профіль, один активний dispatch, новий токен для кожного RUN."""

    def __init__(self):
        self._owner = get_ident()
        self._lock = Lock()
        self._lease: object | None = None
        self._active = False
        self._fault = False

    def _check_owner(self):
        if get_ident() != self._owner:
            raise RuntimeError('PERMISSION_OWNER_REQUIRED')

    def enable(self):
        """Повертає новий токен або None; старий токен не оживає."""
        self._check_owner()
        with self._lock:
            if self._fault or self._active or self._lease is not None:
                return None
            self._lease = object()
            return self._lease

    def stop(self):
        """Не очікує завершення зовнішнього виклику."""
        self._check_owner()
        with self._lock:
            self._lease = None

    @property
    def fault(self):
        with self._lock:
            return self._fault

    def dispatch(self, lease: object, action: Callable[[], object]):
        """Перевірка і резервування — одна операція; lock не охоплює дію."""
        with self._lock:
            if (self._fault or self._active or self._lease is None
                    or lease is not self._lease):
                raise ActionDenied('RECOVERY_ACTION_DENIED')
            self._active = True
        try:
            return action()
        except BaseException:
            # Невизначений результат допущеної дії блокує подальші дозволи.
            with self._lock:
                self._fault = True
                self._lease = None
            raise
        finally:
            with self._lock:
                self._active = False
