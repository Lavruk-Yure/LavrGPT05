"""G05-18: ідентифікація процесу за Windows token, PID та часом створення."""

import argparse
import ctypes as c
import os
from ctypes import wintypes as w
from dataclasses import dataclass, field

from guardian.LGE_Guardian import DEFAULT_GATEWAY, resolve_profiles
from guardian.guardian_config import executable_key
from guardian.java_access_bridge import select_target
from guardian.windows_backend import WindowsBackend


@dataclass(frozen=True)
class NativeIdentity:
    pid: int
    executable: str
    session_id: int
    created: int
    sid: bytes = field(repr=False)


class _TokenUser(c.Structure):
    _fields_ = [("sid", c.c_void_p), ("attributes", w.DWORD)]


def _bind(lib, name, result, *args):
    fn = getattr(lib, name)
    fn.restype = result
    fn.argtypes = args
    return fn


# G07-05B-05D-10: лише метадані відмови для TEST_ONLY діагностики.
# Тип та текст OSError незмінні, winerror навмисно не присвоюємо.
IDENTITY_QUERY_OPERATIONS = frozenset({
    "OPEN_PROCESS", "QUERY_IMAGE", "GET_PROCESS_TIMES", "OPEN_PROCESS_TOKEN",
    "GET_TOKEN_USER", "GET_TOKEN_SESSION",
})


def _require(result, operation, pid):
    if not result:
        last_error = c.get_last_error()
        error = OSError("IDENTITY_QUERY_FAILED")
        setattr(error, "_identity_query", (operation, pid, last_error))
        raise error


class WindowsIdentityAPI:
    """Читання з одного handle процесу; без підвищення привілеїв."""

    def __init__(self):
        if os.name != "nt":
            raise OSError("WINDOWS_REQUIRED")
        kernel = c.WinDLL("kernel32", use_last_error=True)
        security = c.WinDLL("advapi32", use_last_error=True)
        self.open = _bind(
            kernel, "OpenProcess", w.HANDLE, w.DWORD, w.BOOL, w.DWORD
        )
        self.close = _bind(kernel, "CloseHandle", w.BOOL, w.HANDLE)
        self.wait = _bind(
            kernel, "WaitForSingleObject", w.DWORD, w.HANDLE, w.DWORD
        )
        self.image = _bind(
            kernel, "QueryFullProcessImageNameW", w.BOOL,
            w.HANDLE, w.DWORD, w.LPWSTR, c.POINTER(w.DWORD)
        )
        self.times = _bind(
            kernel, "GetProcessTimes", w.BOOL, w.HANDLE,
            *([c.POINTER(w.FILETIME)] * 4)
        )
        self.open_token = _bind(
            security, "OpenProcessToken", w.BOOL,
            w.HANDLE, w.DWORD, c.POINTER(w.HANDLE)
        )
        self.token_info = _bind(
            security, "GetTokenInformation", w.BOOL, w.HANDLE, c.c_int,
            c.c_void_p, w.DWORD, c.POINTER(w.DWORD)
        )
        self.valid_sid = _bind(security, "IsValidSid", w.BOOL, c.c_void_p)
        self.sid_length = _bind(security, "GetLengthSid", w.DWORD, c.c_void_p)

    def _token_buffer(self, token, kind, pid):
        needed = w.DWORD()
        result = self.token_info(token, kind, None, 0, c.byref(needed))
        if result or c.get_last_error() != 122 or not 0 < needed.value <= 65536:
            raise OSError("IDENTITY_QUERY_FAILED")
        buf = c.create_string_buffer(needed.value)
        operation = "GET_TOKEN_USER" if kind == 1 else "GET_TOKEN_SESSION"
        _require(
            self.token_info(token, kind, buf, c.sizeof(buf), c.byref(needed)),
            operation, pid,
        )
        if not 0 < needed.value <= c.sizeof(buf):
            raise OSError("IDENTITY_QUERY_FAILED")
        return buf, needed.value

    def _user(self, token, pid):
        buf, size = self._token_buffer(token, 1, pid)  # TokenUser
        if size < c.sizeof(_TokenUser):
            raise OSError("IDENTITY_QUERY_FAILED")
        sid = _TokenUser.from_buffer(buf).sid
        if not sid or not c.addressof(buf) <= sid <= c.addressof(buf) + size - 8:
            raise OSError("IDENTITY_QUERY_FAILED")
        # SID header: revision, subauthority count, six-byte authority.
        length = 8 + 4 * c.c_ubyte.from_address(sid + 1).value
        if length > 68 or sid + length > c.addressof(buf) + size:
            raise OSError("IDENTITY_QUERY_FAILED")
        if not self.valid_sid(sid) or self.sid_length(sid) != length:
            raise OSError("IDENTITY_QUERY_FAILED")
        return c.string_at(sid, length)

    def read(self, pid):
        if not 0 < pid <= 0xFFFFFFFF:
            raise ValueError("INVALID_PID")
        # PROCESS_QUERY_LIMITED_INFORMATION | SYNCHRONIZE
        handle = self.open(0x101000, False, pid)
        _require(handle, "OPEN_PROCESS", pid)
        try:
            if self.wait(handle, 0) != 258:  # WAIT_TIMEOUT: process alive
                raise OSError("PROCESS_NOT_ALIVE")
            size = w.DWORD(32768)
            path = c.create_unicode_buffer(size.value)
            _require(
                self.image(handle, 0, path, c.byref(size)), "QUERY_IMAGE", pid
            )
            created, exited, kernel, user = (w.FILETIME() for _ in range(4))
            _require(
                self.times(handle, c.byref(created), c.byref(exited),
                           c.byref(kernel), c.byref(user)),
                "GET_PROCESS_TIMES", pid,
            )
            timestamp = (created.dwHighDateTime << 32) | created.dwLowDateTime
            token = w.HANDLE()
            _require(
                self.open_token(handle, 0x0008, c.byref(token)),  # TOKEN_QUERY
                "OPEN_PROCESS_TOKEN", pid,
            )
            try:
                sid = self._user(token, pid)
                buf, used = self._token_buffer(token, 12, pid)  # TokenSessionId
                if used != c.sizeof(w.DWORD):
                    raise OSError("IDENTITY_QUERY_FAILED")
                session = w.DWORD.from_buffer(buf).value
            finally:
                self.close(token)
            if self.wait(handle, 0) != 258:
                raise OSError("PROCESS_NOT_ALIVE")
            return NativeIdentity(pid, path.value, session, timestamp, sid)
        finally:
            self.close(handle)


def _validate(identity, pid):
    if (identity.pid != pid or identity.session_id <= 0
            or identity.created <= 0 or not identity.sid):
        raise RuntimeError("IDENTITY_INVALID")
    executable_key(identity.executable)


class IdentityGuard:
    """Окремий guard для профілю; повторна перевірка перед дією."""

    def __init__(self, api, profile, path, pid, *, owner_pid=None):
        self.api = api
        self.profile = profile
        self.path = executable_key(path)
        self.owner_pid = os.getpid() if owner_pid is None else owner_pid
        if not profile or pid == self.owner_pid:
            raise RuntimeError("IDENTITY_INVALID")
        self.owner = api.read(self.owner_pid)
        self.target = api.read(pid)
        self._check(self.owner, self.target, pid)

    def _check(self, owner, target, pid):
        _validate(owner, self.owner_pid)
        _validate(target, pid)
        if owner.sid != target.sid:
            raise RuntimeError("FOREIGN_USER")
        if owner.session_id != target.session_id:
            raise RuntimeError("FOREIGN_SESSION")
        if executable_key(target.executable) != self.path:
            raise RuntimeError("TARGET_PATH_MISMATCH")

    def verify(self):
        owner = self.api.read(self.owner_pid)
        target = self.api.read(self.target.pid)
        self._check(owner, target, self.target.pid)
        if owner != self.owner or target != self.target:
            raise RuntimeError("IDENTITY_CHANGED")
        return target


def main():
    parser = argparse.ArgumentParser(description="G05-18 READ_ONLY identity")
    parser.add_argument("--config")
    parser.add_argument("--gateway")
    args = parser.parse_args()
    try:
        profiles, _ = resolve_profiles(args.config, {"IB_GATEWAY": args.gateway})
        path = profiles["IB_GATEWAY"] or DEFAULT_GATEWAY
        backend = WindowsBackend([path])
        target = select_target(backend, path)
        guard = IdentityGuard(WindowsIdentityAPI(), "IB_GATEWAY", path, target.pid)
        verified = guard.verify()
        if (verified.session_id != target.session_id
                or select_target(backend, path) != target):
            raise RuntimeError("IDENTITY_CHANGED")
        print("G05-18 READ_ONLY; PROFILE=IB_GATEWAY")
        print(f"PID={verified.pid} SESSION={verified.session_id}")
        print("USER_SID_MATCH=True SESSION_MATCH=True PATH_MATCH=True")
        print("CREATION_TIME_STABLE=True IDENTITY_STABLE=True")
        print("G05-18 PASS; input_actions=0 broker_requests=0")
        return 0
    except (Exception, KeyboardInterrupt) as exc:
        print(f"G05-18 BLOCKED: {type(exc).__name__}")
        if isinstance(exc, (RuntimeError, OSError)) and str(exc) in {
            "IDENTITY_QUERY_FAILED", "PROCESS_NOT_ALIVE", "IDENTITY_INVALID",
            "FOREIGN_USER", "FOREIGN_SESSION", "TARGET_PATH_MISMATCH",
            "IDENTITY_CHANGED", "WINDOWS_REQUIRED", "TARGET_IDENTITY_MISMATCH",
            "TARGET_ABSENT_OR_AMBIGUOUS",
        }:
            print(str(exc))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
