"""G04: тимчасові облікові дані IBKR, без постійного сховища.

Буфери затираються за можливості. Python та Windows не гарантують
відсутності копій у пам'яті, файлі віртуальної пам'яті або дампах.
"""

from collections.abc import Iterator
from contextlib import contextmanager
from threading import RLock


_IB_PROFILES = frozenset(('IB_GATEWAY', 'TWS'))


def _wipe(buffer: bytearray) -> None:
    buffer[:] = b'\x00' * len(buffer)


class CredentialStore:
    """Непостійне сховище, окреме від конфігурації та журналу."""

    __slots__ = ('_entries', '_lock', '_closed', '_borrowed')

    def __init__(self) -> None:
        self._entries: dict[str, tuple[bytearray, bytearray]] = {}
        self._lock = RLock()
        self._closed = False
        self._borrowed = False

    def __repr__(self) -> str:
        return '<CredentialStore RAM_ONLY>'

    def __reduce_ex__(self, _protocol: int):
        raise TypeError('CredentialStore cannot be serialized or copied')

    @staticmethod
    def _check_profile(profile: str) -> None:
        if profile not in _IB_PROFILES:
            raise ValueError('Unsupported credential profile')

    def _check_open(self) -> None:
        if self._closed:
            raise RuntimeError('Credential store is closed')

    def _check_idle(self) -> None:
        if self._borrowed:
            raise RuntimeError('Credential buffer is in use')

    def _erase(self, profile: str) -> None:
        entry = self._entries.pop(profile, None)
        if entry is not None:
            for buffer in entry:
                _wipe(buffer)

    def put(
        self, profile: str, username: bytearray, password: bytearray,
    ) -> None:
        """Приймає UTF-8 bytearray; обидва вхідні буфери затирає навіть
        при відмові. Попередні дані замінює лише після валідації.
        """
        new_user = bytearray()
        new_password = bytearray()
        committed = False
        try:
            if not isinstance(username, bytearray) or not isinstance(
                password, bytearray
            ):
                raise TypeError('Credentials require mutable bytearray buffers')
            self._check_profile(profile)
            if username is password:
                raise ValueError('Credential buffers must be distinct')
            if not username or not password or 0 in username or 0 in password:
                raise ValueError('Invalid credential buffers')
            with self._lock:
                self._check_open()
                self._check_idle()
                new_user.extend(username)
                new_password.extend(password)
                self._erase(profile)
                self._entries[profile] = (new_user, new_password)
                committed = True
        finally:
            if isinstance(username, bytearray):
                _wipe(username)
            if isinstance(password, bytearray):
                _wipe(password)
            if not committed:
                _wipe(new_user)
                _wipe(new_password)

    def has_credentials(self, profile: str) -> bool:
        """Повертає лише факт наявності, без розкриття значень."""
        self._check_profile(profile)
        with self._lock:
            return not self._closed and profile in self._entries

    @contextmanager
    def borrow(self, profile: str) -> Iterator[tuple[memoryview, memoryview]]:
        """Короткочасний доступ лише для майбутнього модуля авторизації.

        Представлення не можна копіювати або зберігати за межами with.
        Не виконувати тривалих операцій під час доступу.
        """
        self._check_profile(profile)
        with self._lock:
            self._check_open()
            self._check_idle()
            if profile not in self._entries:
                raise LookupError('Credentials are not available')
            username, password = self._entries[profile]
            self._borrowed = True
            try:
                with memoryview(username).toreadonly() as user_view:
                    with memoryview(password).toreadonly() as password_view:
                        yield user_view, password_view
            finally:
                self._borrowed = False

    def clear(self, profile: str) -> None:
        """Затирає дані одного профілю."""
        self._check_profile(profile)
        with self._lock:
            self._check_idle()
            self._erase(profile)

    def close(self) -> None:
        """Затирає всі буфери; повторне використання заборонено."""
        with self._lock:
            self._check_idle()
            for profile in tuple(self._entries):
                self._erase(profile)
            self._closed = True

    def __enter__(self) -> 'CredentialStore':
        with self._lock:
            self._check_open()
        return self

    def __exit__(self, *_exception) -> None:
        self.close()


class LgePasswordStore:
    """Окремий RAM_ONLY пароль LGE, без логіна та без IBKR IPC."""

    __slots__ = ('_password', '_lock', '_closed', '_borrowed')

    def __init__(self) -> None:
        self._password = bytearray()
        self._lock = RLock()
        self._closed = False
        self._borrowed = False

    def __repr__(self) -> str:
        return '<LgePasswordStore RAM_ONLY>'

    def __reduce_ex__(self, _protocol: int):
        raise TypeError('LgePasswordStore cannot be serialized or copied')

    def _check_idle(self) -> None:
        if self._borrowed:
            raise RuntimeError('Password buffer is in use')

    def put(self, password: bytearray) -> None:
        """Приймає UTF-8; затирає вхідний буфер навіть при відмові."""
        replacement = bytearray()
        committed = False
        try:
            if not isinstance(password, bytearray):
                raise TypeError('Password requires a mutable bytearray')
            if not 0 < len(password) <= 4096 or 0 in password:
                raise ValueError('INVALID_LGE_PASSWORD')
            if not password.decode('utf-8').strip():
                raise ValueError('INVALID_LGE_PASSWORD')
            with self._lock:
                if self._closed:
                    raise RuntimeError('Password store is closed')
                self._check_idle()
                replacement.extend(password)
                _wipe(self._password)
                self._password = replacement
                committed = True
        finally:
            if isinstance(password, bytearray):
                _wipe(password)
            if not committed:
                _wipe(replacement)

    def has_password(self) -> bool:
        with self._lock:
            return not self._closed and bool(self._password)

    @contextmanager
    def borrow(self) -> Iterator[memoryview]:
        """Короткочасний доступ для майбутнього виконавця входу LGE."""
        with self._lock:
            if self._closed:
                raise RuntimeError('Password store is closed')
            self._check_idle()
            if not self._password:
                raise LookupError('Password is not available')
            self._borrowed = True
            try:
                with memoryview(self._password).toreadonly() as view:
                    yield view
            finally:
                self._borrowed = False

    def clear(self) -> None:
        with self._lock:
            self._check_idle()
            _wipe(self._password)
            self._password = bytearray()

    def close(self) -> None:
        with self._lock:
            self.clear()
            self._closed = True
