"""single_instance.py — OS file lock у межах одного state directory."""

import os
from pathlib import Path


class InstanceLock:
    """Один власник lock-файлу; ОС звільняє lock після завершення процесу."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.stream = None

    def __enter__(self):
        """Захоплює lock або завершується без запуску другого Guardian."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.stream = self.path.open("a+b")
        try:
            if self.stream.seek(0, os.SEEK_END) == 0:
                self.stream.write(b"0")
                self.stream.flush()
            self.stream.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(self.stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(self.stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.stream.close()
            self.stream = None
            raise
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        """Закриття дескриптора звільняє OS lock; файл не видаляється."""
        if self.stream is not None:
            self.stream.close()
            self.stream = None
