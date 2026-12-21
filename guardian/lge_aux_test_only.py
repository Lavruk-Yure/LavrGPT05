"""G07-05B-05H-03-03 TEST_ONLY. Read-only cTrader probe classification."""
import ctypes as c
import re
from ctypes import wintypes as w

from guardian.guardian_config import executable_key
from guardian.process_identity import IdentityGuard


class _UnicodeString(c.Structure):
    _fields_ = [('length', w.USHORT), ('capacity', w.USHORT), ('data', c.c_void_p)]


def read_command(pid):
    """Query only the candidate PID. No process memory reads or child launch."""
    kernel = c.WinDLL('kernel32', use_last_error=True)
    query = c.WinDLL('ntdll').NtQueryInformationProcess
    query.argtypes = [w.HANDLE, w.ULONG, c.c_void_p, w.ULONG, c.POINTER(w.ULONG)]
    query.restype = w.LONG
    kernel.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
    kernel.OpenProcess.restype = w.HANDLE
    kernel.CloseHandle.argtypes = [w.HANDLE]
    handle = kernel.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
    if not handle:
        raise OSError('PROBE_ACCESS')
    try:
        buffer = c.create_string_buffer(65536 + 64)
        used = w.ULONG()
        # ProcessCommandLineInformation, returned as a local UNICODE_STRING.
        status = query(handle, 60, buffer, c.sizeof(buffer), c.byref(used))
        header = _UnicodeString.from_buffer(buffer)
        base = c.addressof(buffer)
        if (status != 0 or not header.data or not header.length
                or header.length % 2 or header.length > header.capacity
                or used.value > c.sizeof(buffer)
                or header.data < base + c.sizeof(header)
                or header.data + header.length > base + used.value):
            raise OSError('PROBE_QUERY')
        return c.wstring_at(header.data, header.length // 2)
    finally:
        kernel.CloseHandle(handle)


def probe_kind(path, command):
    # Match only the two exact subprocess forms emitted by LGE.
    match = re.fullmatch(
        r'(?:"([^"\x00\r\n]+)"|([^\s"\x00]+)) -m '
        r'core\.ctrader_account_(list|snapshot)_probe_runner', command,
    )
    if not match or executable_key(match[1] or match[2]) != executable_key(path):
        return None
    return 'CTRADER_' + match[3].upper()


def classify(monitor, pair, pids, links, reader):
    """Only one direct helper of a previously observed, unchanged pair."""
    if len(pair) != 2 or len(pids) != 3:
        return None
    parent, child = (stamp[0] for stamp in pair)
    if not {parent, child}.issubset(pids):
        return None
    extra, = set(pids) - {parent, child}
    if (links.get(child) != parent or links.get(extra) != child
            or parent not in links or links[parent] in pids):
        return None
    guards = [
        IdentityGuard(monitor.api, 'LGE', monitor.path, pid)
        for pid in (parent, child, extra)
    ]
    identities = [guard.verify() for guard in guards]
    if (tuple((m.pid, m.created) for m in identities[:2]) != pair
            or identities[2].created <= identities[1].created
            or any(g.owner != guards[0].owner for g in guards)
            or any(m.session_id != monitor.backend.session_id for m in identities)):
        return None
    kind = probe_kind(monitor.path, reader(extra))
    if not kind or monitor.inventory_pids() != set(pids):
        return None
    current = monitor.backend.api.parent_pids()
    if any(current.get(pid) != links[pid] for pid in pids):
        return None
    for guard in guards:
        guard.verify()
    return kind
