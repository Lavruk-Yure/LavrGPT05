"""G02 TEST_ONLY: Windows process inventory, explicit launch and passive TCP ownership.

No broker protocol, credentials, process termination or Windows configuration.
Native API is instantiated only on Windows; test doubles may run elsewhere.
"""

import ctypes
import ntpath
import os
import socket
import struct
import subprocess
from ctypes import wintypes as w
from pathlib import Path

from .guardian_config import executable_key
from .process_monitor import ProcessIdentity, current_session_id


class _Entry(ctypes.Structure):
    _fields_ = [
        ("size", w.DWORD),
        ("usage", w.DWORD),
        ("pid", w.DWORD),
        ("heap", ctypes.c_size_t),
        ("module", w.DWORD),
        ("threads", w.DWORD),
        ("parent", w.DWORD),
        ("priority", w.LONG),
        ("flags", w.DWORD),
        ("exe", w.WCHAR * 260),
    ]


class WindowsAPI:
    """Thin Win32 adapter; incomplete candidate inventory fails closed."""

    def __init__(self):
        if os.name != "nt":
            raise OSError("Windows backend requires Windows")
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        ip = ctypes.WinDLL("iphlpapi", use_last_error=True)
        self._snapshot = self._bind(
            k, "CreateToolhelp32Snapshot", w.HANDLE, w.DWORD, w.DWORD
        )
        self._first = self._bind(
            k, "Process32FirstW", w.BOOL, w.HANDLE, ctypes.POINTER(_Entry)
        )
        self._next = self._bind(
            k, "Process32NextW", w.BOOL, w.HANDLE, ctypes.POINTER(_Entry)
        )
        self._open = self._bind(k, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD)
        self._close = self._bind(k, "CloseHandle", w.BOOL, w.HANDLE)
        self._image = self._bind(
            k,
            "QueryFullProcessImageNameW",
            w.BOOL,
            w.HANDLE,
            w.DWORD,
            w.LPWSTR,
            ctypes.POINTER(w.DWORD),
        )
        self._session = self._bind(
            k, "ProcessIdToSessionId", w.BOOL, w.DWORD, ctypes.POINTER(w.DWORD)
        )
        self._tcp = self._bind(
            ip,
            "GetExtendedTcpTable",
            w.DWORD,
            ctypes.c_void_p,
            ctypes.POINTER(w.DWORD),
            w.BOOL,
            w.DWORD,
            ctypes.c_int,
            w.DWORD,
        )

    @staticmethod
    def _bind(lib, name, result, *args):
        fn = getattr(lib, name)
        fn.restype = result
        fn.argtypes = args
        return fn

    @staticmethod
    def _error():
        return ctypes.WinError(ctypes.get_last_error())

    def inventory(self, names):
        """Inspect all matching basenames across all sessions, not just own."""
        handle = self._snapshot(2, 0)  # TH32CS_SNAPPROCESS
        if handle in (None, ctypes.c_void_p(-1).value):
            raise self._error()
        entries = []
        try:
            entry = _Entry()
            entry.size = ctypes.sizeof(entry)
            more = self._first(handle, ctypes.byref(entry))
            while more:
                if entry.exe.casefold() in names:
                    entries.append(self._identity(entry.pid))
                more = self._next(handle, ctypes.byref(entry))
            if ctypes.get_last_error() != 18:  # ERROR_NO_MORE_FILES
                raise self._error()
        finally:
            self._close(handle)
        return entries

    def parent_pids(self):
        """Окремий Toolhelp snapshot зв'язків PID, без командних рядків."""
        handle = self._snapshot(2, 0)
        if handle in (None, ctypes.c_void_p(-1).value):
            raise self._error()
        parents = {}
        try:
            entry = _Entry()
            entry.size = ctypes.sizeof(entry)
            more = self._first(handle, ctypes.byref(entry))
            while more:
                if entry.pid in parents:
                    raise RuntimeError("PROCESS_INVENTORY_AMBIGUOUS")
                parents[entry.pid] = entry.parent
                more = self._next(handle, ctypes.byref(entry))
            if ctypes.get_last_error() != 18:
                raise self._error()
        finally:
            self._close(handle)
        return parents

    def _identity(self, pid):
        handle = self._open(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
        if not handle:
            raise self._error()
        try:
            size = w.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if not self._image(handle, 0, buf, ctypes.byref(size)):
                raise self._error()
            session = w.DWORD()
            if not self._session(pid, ctypes.byref(session)):
                raise self._error()
            return ProcessIdentity(pid, buf.value, session.value)
        finally:
            self._close(handle)

    def listener_pids(self, port):
        """Read IPv4 and IPv6 owner-PID LISTEN tables; do not open a socket."""
        owners = set()
        for family in (socket.AF_INET, socket.AF_INET6):
            size = w.DWORD(0)
            for _ in range(5):
                buf = ctypes.create_string_buffer(max(size.value, 4))
                size.value = ctypes.sizeof(buf)
                rc = self._tcp(buf, ctypes.byref(size), False, family, 3, 0)
                if rc == 122:  # ERROR_INSUFFICIENT_BUFFER
                    continue
                if rc:
                    raise ctypes.WinError(rc)
                owners.update(parse_listeners(buf.raw, family, port))
                break
            else:
                raise OSError("TCP table changed repeatedly")
        return owners


def parse_listeners(raw, family, port):
    """Decode documented fixed-width MIB_TCP[6]ROW_OWNER_PID layouts."""
    if family == socket.AF_INET:
        stride, port_off, pid_off = 24, 8, 20
    elif family == socket.AF_INET6:
        stride, port_off, pid_off = 56, 20, 52
    else:
        raise ValueError("Unsupported address family")
    if len(raw) < 4:
        raise ValueError("Incomplete TCP header")
    count = struct.unpack_from("<I", raw)[0]
    if len(raw) < 4 + count * stride:
        raise ValueError("Incomplete TCP table")
    owners = set()
    for i in range(count):
        offset = 4 + i * stride
        local_port = struct.unpack_from("!H", raw, offset + port_off)[0]
        if local_port == port:
            owners.add(struct.unpack_from("<I", raw, offset + pid_off)[0])
    return owners


class WindowsBackend:
    """Explicit allowlist, own session only, fresh inventory before launch.

    Launch defaults to disabled. Test harness explicitly permits only its
    temporary dummy executable. No production entrypoint in G02.
    """

    def __init__(
        self,
        executables,
        *,
        launch_paths=(),
        arguments=None,
        api=None,
        session_provider=current_session_id,
        launcher=None
    ):
        self.paths = {executable_key(p): p for p in executables}
        self.allowed = {executable_key(p) for p in launch_paths}
        if not self.allowed <= self.paths.keys():
            raise ValueError("Launch path not monitored")
        self.names = {ntpath.basename(p).casefold() for p in self.paths.values()}
        self.arguments = {
            executable_key(p): tuple(a) for p, a in (arguments or {}).items()
        }
        self.api = api if api is not None else WindowsAPI()
        self.session_provider = session_provider
        self.session_id = session_provider()
        if self.session_id <= 0:
            raise ValueError("Interactive session required")
        self.launcher = launcher if launcher is not None else subprocess.Popen
        self.children = []

    def snapshot(self):
        return self.api.inventory(self.names)

    def start(self, executable):
        key = executable_key(executable)
        if key not in self.allowed:
            raise PermissionError("Launch not explicitly enabled")
        if self.session_provider() != self.session_id:
            raise RuntimeError("Session changed")
        path = self.paths[key]
        if not Path(path).is_file():
            raise FileNotFoundError(path)
        # Conservative: same executable basename even at another path/session
        # is a launch conflict. Never kill or replace it automatically.
        if any(
            ntpath.basename(p.executable).casefold() == ntpath.basename(path).casefold()
            for p in self.snapshot()
        ):
            raise RuntimeError("Process already present or ambiguous")
        self.children = [p for p in self.children if p.poll() is None]
        if any(executable_key(p.args[0]) == key for p in self.children):
            raise RuntimeError("Previously launched process still present")
        child = self.launcher(
            [path, *self.arguments.get(key, ())],
            cwd=str(Path(path).parent),
            shell=False,
        )
        self.children.append(child)

    def listener_status(self, port, expected_pid):
        """Passive readiness evidence; never a reason to restart a process."""
        if not 1 <= port <= 65535 or expected_pid <= 0:
            raise ValueError("Invalid listener query")
        owners = self.api.listener_pids(port)
        if not owners:
            return "NOT_LISTENING"
        if owners == {expected_pid}:
            return "LISTENING_OWNED"
        return "LISTENER_CONFLICT"
