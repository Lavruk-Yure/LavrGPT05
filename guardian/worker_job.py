"""G05-20B2B1: ізоляція тестового worker; без JAB та облікових даних."""
from __future__ import annotations

import ctypes as c
import os
import subprocess
import sys
from pathlib import Path

DWORD = c.c_uint32
BOOL = c.c_int32
HANDLE = c.c_void_p
SIZE_T = c.c_size_t
PTR = c.c_void_p

KILL_ON_CLOSE = 0x2000
JOB_LIST = 0x0002000D
HANDLE_LIST = 0x00020002
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 258


class BasicLimits(c.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", c.c_int64),
        ("PerJobUserTimeLimit", c.c_int64),
        ("LimitFlags", DWORD),
        ("MinimumWorkingSetSize", SIZE_T),
        ("MaximumWorkingSetSize", SIZE_T),
        ("ActiveProcessLimit", DWORD),
        ("Affinity", SIZE_T),
        ("PriorityClass", DWORD),
        ("SchedulingClass", DWORD),
    ]


class ExtendedLimits(c.Structure):
    _fields_ = [
        ("BasicLimitInformation", BasicLimits),
        ("IoInfo", c.c_uint64 * 6),
        ("ProcessMemoryLimit", SIZE_T),
        ("JobMemoryLimit", SIZE_T),
        ("PeakProcessMemoryUsed", SIZE_T),
        ("PeakJobMemoryUsed", SIZE_T),
    ]


class StartupInfo(c.Structure):
    _fields_ = [
        ("cb", DWORD), ("lpReserved", PTR), ("lpDesktop", PTR),
        ("lpTitle", PTR), ("dwX", DWORD), ("dwY", DWORD),
        ("dwXSize", DWORD), ("dwYSize", DWORD),
        ("dwXCountChars", DWORD), ("dwYCountChars", DWORD),
        ("dwFillAttribute", DWORD), ("dwFlags", DWORD),
        ("wShowWindow", c.c_uint16), ("cbReserved2", c.c_uint16),
        ("lpReserved2", PTR), ("hStdInput", HANDLE),
        ("hStdOutput", HANDLE), ("hStdError", HANDLE),
    ]


class StartupInfoEx(c.Structure):
    _fields_ = [("StartupInfo", StartupInfo), ("lpAttributeList", PTR)]


class ProcessInfo(c.Structure):
    _fields_ = [
        ("hProcess", HANDLE), ("hThread", HANDLE),
        ("dwProcessId", DWORD), ("dwThreadId", DWORD),
    ]


def dummy_command(seconds: int) -> list[str]:
    """Тільки локальний нешкідливий Python-процес для цього етапу."""
    if type(seconds) is not int or not 0 <= seconds <= 120:
        raise ValueError("DUMMY_DURATION_INVALID")
    if getattr(sys, "frozen", False):
        raise RuntimeError("FROZEN_TEST_NOT_SUPPORTED")
    executable = Path(getattr(sys, "_base_executable", None) or sys.executable)
    if not executable.is_absolute() or not executable.is_file():
        raise RuntimeError("INTERPRETER_UNAVAILABLE")
    return [str(executable), "-I", "-c", f"import time; time.sleep({seconds})"]


class JobAPI:
    def __init__(self):
        if os.name != "nt" or c.sizeof(PTR) != 8:
            raise RuntimeError("WINDOWS_X64_REQUIRED")
        dll = c.WinDLL("kernel32", use_last_error=True)

        def bind(name, result, *args):
            fn = getattr(dll, name)
            fn.restype = result
            fn.argtypes = args
            return fn

        self.create_job = bind("CreateJobObjectW", HANDLE, PTR, PTR)
        self.set_job = bind("SetInformationJobObject", BOOL,
                            HANDLE, c.c_int, PTR, DWORD)
        self.init_attrs = bind("InitializeProcThreadAttributeList", BOOL,
                               PTR, DWORD, DWORD, c.POINTER(SIZE_T))
        self.update_attrs = bind("UpdateProcThreadAttribute", BOOL,
                                 PTR, DWORD, SIZE_T, PTR, SIZE_T, PTR, PTR)
        self.delete_attrs = bind("DeleteProcThreadAttributeList", None, PTR)
        self.create_process = bind(
            "CreateProcessW", BOOL, c.c_wchar_p, c.POINTER(c.c_wchar),
            PTR, PTR, BOOL, DWORD, PTR, c.c_wchar_p,
            c.POINTER(StartupInfoEx), c.POINTER(ProcessInfo),
        )
        self.in_job = bind("IsProcessInJob", BOOL, HANDLE, HANDLE,
                           c.POINTER(BOOL))
        self.resume = bind("ResumeThread", DWORD, HANDLE)
        self.close = bind("CloseHandle", BOOL, HANDLE)
        self.wait = bind("WaitForSingleObject", DWORD, HANDLE, DWORD)
        self.terminate = bind("TerminateProcess", BOOL, HANDLE, DWORD)
        self.open_process = bind("OpenProcess", HANDLE, DWORD, BOOL, DWORD)
        self.exit_code = bind("GetExitCodeProcess", BOOL, HANDLE, c.POINTER(DWORD))


def require(ok, reason):
    if not ok:
        raise OSError(c.get_last_error(), reason)


class JobWorker:
    """Внутрішня основа приватного job для ізольованих тестів."""

    def __init__(self):
        self.api = JobAPI()
        self.job = None
        self.process = None
        self.pid = None

    def _start(self, command, *, inherited_handles=()):
        if self.job or self.process:
            raise RuntimeError("WORKER_ALREADY_STARTED")
        api = self.api
        self.job = api.create_job(None, None)
        require(self.job, "CREATE_JOB_FAILED")
        info = ProcessInfo()
        attrs = None
        initialized = False
        try:
            limits = ExtendedLimits()
            limits.BasicLimitInformation.LimitFlags = KILL_ON_CLOSE
            require(api.set_job(self.job, 9, c.byref(limits), c.sizeof(limits)),
                    "SET_JOB_FAILED")
            size = SIZE_T()
            attr_count = 2 if inherited_handles else 1
            api.init_attrs(None, attr_count, 0, c.byref(size))
            require(0 < size.value <= 65536, "ATTR_SIZE_INVALID")
            attrs = c.create_string_buffer(size.value)
            require(api.init_attrs(attrs, attr_count, 0, c.byref(size)),
                    "ATTR_INIT_FAILED")
            initialized = True
            jobs = (HANDLE * 1)(self.job)
            require(api.update_attrs(attrs, 0, JOB_LIST, jobs, c.sizeof(jobs),
                                     None, None), "ATTR_JOB_FAILED")
            if inherited_handles:
                handles = (HANDLE * len(inherited_handles))(*inherited_handles)
                require(api.update_attrs(attrs, 0, HANDLE_LIST, handles,
                                         c.sizeof(handles), None, None),
                        "ATTR_HANDLES_FAILED")
            startup = StartupInfoEx()
            startup.StartupInfo.cb = c.sizeof(startup)
            startup.lpAttributeList = c.addressof(attrs)
            cmdline = c.create_unicode_buffer(subprocess.list2cmdline(command))
            # EXTENDED_STARTUPINFO_PRESENT | CREATE_SUSPENDED | CREATE_NO_WINDOW
            require(api.create_process(command[0], cmdline, None, None,
                                       bool(inherited_handles),
                                       0x08080004, None, None, c.byref(startup),
                                       c.byref(info)), "CREATE_PROCESS_FAILED")
            self.process = info.hProcess
            self.pid = info.dwProcessId
            member = BOOL()
            require(api.in_job(self.process, self.job, c.byref(member)),
                    "JOB_QUERY_FAILED")
            require(member.value, "JOB_MEMBERSHIP_REQUIRED")
            require(api.resume(info.hThread) == 1, "RESUME_FAILED")
        # noinspection PyBroadException
        except BaseException:
            # Не залишати навіть призупиненого worker у разі помилки запуску.
            if self.process:
                api.terminate(self.process, 1)
            self.close()
            raise
        finally:
            if info.hThread:
                api.close(info.hThread)
            if initialized:
                api.delete_attrs(attrs)

    def wait(self, timeout_ms: int) -> bool:
        if not self.process or type(timeout_ms) is not int:
            raise RuntimeError("WORKER_WAIT_INVALID")
        if not 0 <= timeout_ms <= 120000:
            raise ValueError("WORKER_TIMEOUT_INVALID")
        result = self.api.wait(self.process, timeout_ms)
        if result == WAIT_OBJECT_0:
            return True
        if result == WAIT_TIMEOUT:
            return False
        raise OSError("WORKER_WAIT_FAILED")

    def close(self):
        """Закрити єдиний job handle; підтвердити завершення worker."""
        if self.job:
            require(self.api.close(self.job), "JOB_CLOSE_FAILED")
            self.job = None
        if self.process:
            try:
                if not self.wait(5000):
                    raise RuntimeError("WORKER_EXIT_UNCONFIRMED")
            finally:
                require(self.api.close(self.process), "PROCESS_CLOSE_FAILED")
                self.process = None

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()


class DummyJobWorker(JobWorker):
    """Окремий приватний job, лише для власного тестового процесу."""

    def __init__(self, seconds=120):
        super().__init__()
        self._start(dummy_command(seconds))
