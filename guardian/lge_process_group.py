"""G07-05A: сувора ідентифікація пари PyInstaller LGE, без UI-дій."""

import ctypes as c
import ntpath
from ctypes import wintypes as w
from typing import Callable, cast

from guardian.guardian_config import executable_key
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI


class LgeGroupGuard:
    """Два EXE одного користувача, сеансу та шляху, один зв'язок parent-child."""

    def __init__(self, backend, path, *, api=None, parent_reader=None,
                 owner_pid=None, isolated=False):
        self.backend = backend
        self.path = path
        self.isolated = isolated
        self.api = WindowsIdentityAPI() if api is None else api
        self.parent_reader = (backend.api.parent_pids if parent_reader is None
                              else parent_reader)
        parent, child = self._pair()
        self.parent = IdentityGuard(self.api, 'LGE', path, parent,
                                    owner_pid=owner_pid)
        self.child = IdentityGuard(self.api, 'LGE', path, child,
                                   owner_pid=owner_pid)
        if self.parent.owner != self.child.owner:
            raise RuntimeError('LGE_OWNER_CHANGED')
        if self.parent.target.created >= self.child.target.created:
            raise RuntimeError('LGE_PARENT_CREATION_INVALID')
        self.verify()

    def _pair(self):
        entries = self.backend.snapshot()
        name = ntpath.basename(self.path).casefold()
        key = executable_key(self.path)
        matches = [p for p in entries
                   if ntpath.basename(p.executable).casefold() == name]
        if self.isolated and len(entries) != len(matches):
            raise RuntimeError('ISOLATION_REQUIRED')
        if len(matches) != 2 or any(
            executable_key(p.executable) != key
            or p.session_id != self.backend.session_id for p in matches
        ):
            raise RuntimeError('LGE_GROUP_INVALID')
        pids = {p.pid for p in matches}
        links = self.parent_reader()
        if (len(pids) != 2 or not pids <= links.keys()
                or any(links[pid] == pid for pid in pids)):
            raise RuntimeError('LGE_GROUP_INVALID')
        pairs = [(links[pid], pid) for pid in pids
                 if links[pid] in pids and links[pid] != pid]
        if len(pairs) != 1:
            raise RuntimeError('LGE_PARENT_LINK_INVALID')
        return pairs[0]

    def verify(self):
        expected = self.parent.target.pid, self.child.target.pid
        self.parent.verify()
        self.child.verify()
        if self._pair() != expected:
            raise RuntimeError('LGE_GROUP_CHANGED')
        self.parent.verify()
        return self.child.verify()

    def window(self, reader=None):
        self.verify()
        if reader is None:
            reader = visible_group_windows
        pids = self.parent.target.pid, self.child.target.pid
        windows = reader(pids)
        if len(windows) != 1 or windows[0][0] != pids[1]:
            raise RuntimeError('LGE_WINDOW_AMBIGUOUS')
        self.verify()
        if reader(pids) != windows:
            raise RuntimeError('LGE_WINDOW_CHANGED')
        return windows[0][1]


def window_owner_pid(hwnd):
    """Поточний власник HWND за Win32; 0, якщо вікно вже недоступне."""
    user = c.WinDLL('user32', use_last_error=True)
    get_pid = user.GetWindowThreadProcessId
    get_pid.argtypes = [w.HWND, c.POINTER(w.DWORD)]
    get_pid.restype = w.DWORD
    owner = w.DWORD()
    return owner.value if get_pid(hwnd, c.byref(owner)) else 0


def visible_group_windows(pids):
    """Усі видимі верхні вікна обох процесів; тільки PID та HWND."""
    user = c.WinDLL('user32', use_last_error=True)
    callback_type = c.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
    get_pid = user.GetWindowThreadProcessId
    get_pid.argtypes = [w.HWND, c.POINTER(w.DWORD)]
    get_pid.restype = w.DWORD
    visible = user.IsWindowVisible
    visible.argtypes = [w.HWND]
    visible.restype = w.BOOL
    enum = user.EnumWindows
    enum.argtypes = [callback_type, w.LPARAM]
    enum.restype = w.BOOL
    windows = []

    def collect(hwnd, _param):
        owner = w.DWORD()
        if get_pid(hwnd, c.byref(owner)) and owner.value in pids and visible(hwnd):
            windows.append((owner.value, hwnd))
        return True

    make_callback = cast(
        Callable[[Callable[..., bool]], object], cast(object, callback_type)
    )
    enum_callback = make_callback(collect)
    if not enum(enum_callback, 0):
        raise c.WinError(c.get_last_error())
    return tuple(sorted(windows))
