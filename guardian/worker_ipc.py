"""G05-20B2B2: синтетична перевірка RAM_ONLY IPC; без JAB та входу."""

import argparse
import ctypes as c
import os
import struct
import sys
from pathlib import Path

from guardian.guardian_credentials import CredentialStore
from guardian.worker_job import DWORD, JobWorker, require

PROFILE = "IB_GATEWAY"
# Лише відомі синтетичні дані, не вводити реальні облікові дані.
TEST_USER: bytes = b"guardian-ipc-test"
TEST_PASSWORD: bytes = b"synthetic-only-42"
HEADER = struct.Struct("<4sHH")
MAX_FIELD = 128


def wipe(buffer: bytearray) -> None:
    """Затерти власний змінюваний буфер."""
    buffer[:] = b"\x00" * len(buffer)


def make_frame(store: CredentialStore) -> bytearray:
    """Копіювати тільки синтетичну пару в обмежений змінюваний буфер."""
    with store.borrow(PROFILE) as (user, password):
        if user != TEST_USER or password != TEST_PASSWORD:
            raise ValueError("SYNTHETIC_ONLY")
        frame = bytearray(HEADER.pack(b"LGE1", len(user), len(password)))
        try:
            frame.extend(user)
            frame.extend(password)
            return frame
        # noinspection PyBroadException
        except BaseException:
            wipe(frame)
            raise


def read_exact(stream, buffer: bytearray) -> None:
    """Читати в наданий буфер, без незмінних копій payload."""
    with memoryview(buffer) as view:
        offset = 0
        while offset < len(view):
            count = stream.readinto(view[offset:])
            if not count or count > len(view) - offset:
                raise ValueError("IPC_TRUNCATED")
            offset += count


def receive(stream) -> None:
    """Перевірити єдине повідомлення та EOF; не повертати його вміст."""
    header = bytearray(HEADER.size)
    user = bytearray()
    password = bytearray()
    extra = bytearray(1)
    try:
        read_exact(stream, header)
        magic, user_len, password_len = HEADER.unpack(header)
        if (
            magic != b"LGE1"
            or not 0 < user_len <= MAX_FIELD
            or not 0 < password_len <= MAX_FIELD
        ):
            raise ValueError("IPC_HEADER_INVALID")
        user = bytearray(user_len)
        password = bytearray(password_len)
        read_exact(stream, user)
        read_exact(stream, password)
        if stream.readinto(extra) != 0:
            raise ValueError("IPC_EXTRA_DATA")
        if user != TEST_USER or password != TEST_PASSWORD:
            raise ValueError("SYNTHETIC_ONLY")
        with CredentialStore() as store:
            store.put(PROFILE, user, password)
            with store.borrow(PROFILE) as (received_user, received_password):
                if received_user != TEST_USER or received_password != TEST_PASSWORD:
                    raise RuntimeError("IPC_PAIR_MISMATCH")
    finally:
        for buffer in (header, user, password, extra):
            wipe(buffer)


def worker_command(handle: int) -> list[str]:
    """Передавати лише дескриптор і PID, без payload."""
    if type(handle) is not int or handle <= 0:
        raise ValueError("IPC_HANDLE_INVALID")
    if getattr(sys, "frozen", False):
        raise RuntimeError("FROZEN_TEST_NOT_SUPPORTED")
    executable = Path(getattr(sys, "_base_executable", None) or sys.executable)
    if not executable.is_absolute() or not executable.is_file():
        raise RuntimeError("INTERPRETER_UNAVAILABLE")
    source = Path(__file__).resolve().parent.parent
    bootstrap = (
        "import sys; sys.path.insert(0, sys.argv.pop(1)); "
        "from guardian.worker_ipc import main; raise SystemExit(main())"
    )
    return [
        str(executable),
        "-I",
        "-c",
        bootstrap,
        str(source),
        "--worker",
        str(handle),
        "--owner",
        str(os.getpid()),
    ]


def worker(handle: int, owner: int) -> None:
    """Прийняти лише синтетичні дані з успадкованого каналу."""
    import msvcrt

    if owner != os.getppid() or handle <= 0:
        raise RuntimeError("IPC_OWNER_INVALID")
    os.set_handle_inheritable(handle, False)
    fd = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    with os.fdopen(fd, "rb", buffering=0) as stream:
        receive(stream)


class SyntheticPipeWorker(JobWorker):
    """Job і один успадкований read handle; без операцій із Gateway."""

    def start(self, read_handle: int) -> None:
        os.set_handle_inheritable(read_handle, True)
        try:
            self._start(worker_command(read_handle), inherited_handles=(read_handle,))
        finally:
            os.set_handle_inheritable(read_handle, False)

    def code(self) -> int:
        if not self.process:
            raise RuntimeError("IPC_WORKER_UNAVAILABLE")
        status = DWORD()
        require(
            self.api.exit_code(self.process, c.byref(status)), "IPC_EXIT_CODE_FAILED"
        )
        return status.value


def exchange(frame: bytearray) -> int:
    """Один малий синтетичний пакет; повернути лише код завершення."""
    import msvcrt

    # Навмисно не універсальний transport для справжніх credentials.
    if not 0 < len(frame) <= 64:
        raise ValueError("IPC_TEST_FRAME_SIZE")
    read_fd: int | None
    write_fd: int | None
    read_fd, write_fd = os.pipe()
    try:
        with SyntheticPipeWorker() as child:
            child.start(msvcrt.get_osfhandle(read_fd))
            os.close(read_fd)
            read_fd = None
            # Пакет <=64 байти, значно менший за буфер Windows os.pipe.
            # У цьому smoke запис синхронний; загальний IPC ще не готовий.
            if os.write(write_fd, frame) != len(frame):
                raise RuntimeError("IPC_SHORT_WRITE")
            os.close(write_fd)
            write_fd = None
            if not child.wait(5000):
                raise RuntimeError("IPC_WORKER_TIMEOUT")
            return child.code()
    finally:
        if read_fd is not None:
            os.close(read_fd)
        if write_fd is not None:
            os.close(write_fd)


def smoke() -> int:
    with CredentialStore() as store:
        store.put(PROFILE, bytearray(TEST_USER), bytearray(TEST_PASSWORD))
        frame = make_frame(store)
        try:
            if exchange(frame) != 0:
                raise RuntimeError("IPC_WORKER_REJECTED")
        finally:
            wipe(frame)
    print("G05-20B2B2A SYNTHETIC_ONLY; JOB_IPC=PASS")
    print("FRAME_ACCEPTED=True WORKER_EXIT=0")
    print("gateway_actions=0 login_actions=0 broker_requests=0")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Synthetic Job IPC test")
    parser.add_argument("--worker", type=int)
    parser.add_argument("--owner", type=int)
    args = parser.parse_args()
    if os.name != "nt":
        print("G05-20B2B2A BLOCKED: WINDOWS_REQUIRED")
        return 2
    # noinspection PyBroadException
    try:
        if args.worker is not None:
            worker(args.worker, args.owner)
            return 0
        if args.owner is not None:
            return 2
        return smoke()
    except (Exception, KeyboardInterrupt):
        # Без traceback або значень пакета в діагностиці.
        if args.worker is None:
            print("G05-20B2B2A BLOCKED; NO_GATEWAY_ACTIONS")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
