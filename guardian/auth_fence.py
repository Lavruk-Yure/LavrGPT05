"""G05-20B1: безсекретний персистентний бар'єр повтору авторизації."""

import sqlite3
from contextlib import ExitStack, closing
from pathlib import Path

from guardian.single_instance import InstanceLock


class AuthFence:
    """Один власник локального сховища; PENDING переживає завершення процесу.

    Не зберігає PID, SID або облікові дані. Сховище створюється лише явно.
    Відновлення після успадкованого PENDING потребує окремої процедури.
    """

    def __init__(self, directory: Path) -> None:
        self.path = directory.resolve() / "auth_fence.sqlite3"
        self.lock_path = self.path.with_suffix(".lock")
        self._connection: sqlite3.Connection | None = None
        self._stack: ExitStack | None = None
        self._armed_here = False
        self._submission_claimed = False

    def _connect(self) -> sqlite3.Connection:
        uri = self.path.as_uri() + "?mode=rw"
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
        try:
            result = connection.execute("PRAGMA journal_mode").fetchone()
            if result != ("delete",):
                raise RuntimeError("FENCE_JOURNAL_MODE")
            connection.execute("PRAGMA synchronous=EXTRA")
            if connection.execute("PRAGMA synchronous").fetchone() != (3,):
                raise RuntimeError("FENCE_SYNC_MODE")
            return connection
        except BaseException:
            connection.close()
            raise

    def provision(self) -> None:
        """Явне первинне створення, лише для нового тестового сховища."""
        with InstanceLock(self.lock_path):
            with self.path.open("xb"):
                pass
            with closing(self._connect()) as connection, connection:
                connection.execute("PRAGMA user_version=1")
                connection.execute(
                    "CREATE TABLE fence (id INTEGER PRIMARY KEY CHECK(id=1), "
                    "pending INTEGER NOT NULL CHECK(pending IN (0,1)))"
                )
                connection.execute("INSERT INTO fence VALUES (1, 0)")

    def __enter__(self):
        if self._stack is not None:
            raise RuntimeError("FENCE_ALREADY_OPEN")
        # noinspection PyAbstractClass
        with ExitStack() as stack:
            stack.enter_context(InstanceLock(self.lock_path))
            self._connection = stack.enter_context(closing(self._connect()))
            try:
                self.pending()
            except BaseException:
                self._connection = None
                raise
            self._armed_here = False
            self._submission_claimed = False
            self._stack = stack.pop_all()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        stack = self._stack
        self._stack = None
        self._connection = None
        self._armed_here = False
        self._submission_claimed = False
        if stack is not None:
            stack.close()

    def _db(self) -> sqlite3.Connection:
        if self._connection is None or not self.path.is_file():
            raise RuntimeError("FENCE_UNAVAILABLE")
        return self._connection

    def pending(self) -> bool:
        connection = self._db()
        if connection.execute("PRAGMA user_version").fetchone() != (1,):
            raise RuntimeError("FENCE_SCHEMA_INVALID")
        rows = connection.execute("SELECT id, pending FROM fence").fetchall()
        if rows not in ([(1, 0)], [(1, 1)]):
            raise RuntimeError("FENCE_STATE_INVALID")
        return rows == [(1, 1)]

    def arm(self) -> None:
        """Зафіксувати PENDING до виклику зовнішньої дії."""
        connection = self._db()
        if self._armed_here or self.pending():
            raise RuntimeError("FENCE_ALREADY_PENDING")
        with connection:
            cursor = connection.execute(
                "UPDATE fence SET pending=1 WHERE id=1 AND pending=0"
            )
            if cursor.rowcount != 1:
                raise RuntimeError("FENCE_TRANSITION_FAILED")
        self._armed_here = True

    def claim_submission(self) -> None:
        """Один dispatch для PENDING, встановленого поточним власником."""
        if not self._armed_here or self._submission_claimed or not self.pending():
            raise RuntimeError("FENCE_SUBMISSION_NOT_OWNED")
        self._submission_claimed = True

    def resolve_ready(self) -> None:
        """Викликати тільки після READY тієї ж спроби в поточному циклі."""
        connection = self._db()
        if not self._armed_here or not self.pending():
            raise RuntimeError("FENCE_OPERATOR_REQUIRED")
        with connection:
            cursor = connection.execute(
                "UPDATE fence SET pending=0 WHERE id=1 AND pending=1"
            )
            if cursor.rowcount != 1:
                raise RuntimeError("FENCE_TRANSITION_FAILED")
        self._armed_here = False
        self._submission_claimed = False
