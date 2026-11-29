"""process_monitor.py — контракт спостереження за процесами G01.

Рішення приймається за повним шляхом EXE та session ID, не за іменем.
Windows inventory/launcher для реальних застосунків відкладено до G02.
"""

from dataclasses import dataclass
import os
from typing import Protocol

from .guardian_config import executable_key


@dataclass(frozen=True)
class ProcessIdentity:
    """Ідентичність процесу, отримана адаптером спостереження."""

    pid: int
    executable: str
    session_id: int


class ProcessBackend(Protocol):
    """Ін'єктований адаптер; неповний inventory має викликати виняток."""

    def snapshot(self) -> list[ProcessIdentity]:
        """Повертає повний доступний inventory контрольованих процесів."""
        ...

    def start(self, executable: str) -> None:
        """Запитує запуск; успіх перевіряється наступним inventory."""
        ...


def matching_processes(
    processes: list[ProcessIdentity], executable: str, session_id: int
) -> tuple[list[ProcessIdentity], list[ProcessIdentity]]:
    """Розділяє точні збіги шляху на локальний та інші сеанси."""
    key = executable_key(executable)
    matches = [p for p in processes if executable_key(p.executable) == key]
    return (
        [p for p in matches if p.session_id == session_id],
        [p for p in matches if p.session_id != session_id],
    )


def current_session_id() -> int:
    """Отримує ID власного Windows-сеансу; POSIX — лише для G01 тестів."""
    if os.name != "nt":
        return os.getsid(0)
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    fn = kernel.ProcessIdToSessionId
    fn.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.DWORD)]
    fn.restype = wintypes.BOOL
    session = wintypes.DWORD()
    if not fn(os.getpid(), ctypes.byref(session)):
        raise ctypes.WinError(ctypes.get_last_error())
    return session.value
