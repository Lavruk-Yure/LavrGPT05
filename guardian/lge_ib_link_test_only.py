"""guardian.lge_ib_link_test_only, G07-05B-05H-06-06-01 TEST_ONLY.

Observe a manually authenticated Paper session. Combine Windows TCP owner
tables and the IB item of the existing LGE status combo. Pin the original
process identities. Emit only enumerated evidence and PIDs. No UI actions,
credentials, API requests, order controls or recovery permissions.
"""

import argparse
import ctypes
import ipaddress
import ntpath
import re
import socket
import struct
import time
from ctypes import wintypes
from dataclasses import dataclass

from guardian.lge_launch_test_only import PaperPermit
from guardian.lge_monitor_test_only import LgeMonitor
from guardian.lge_native_auth import MAIN, LgeUIA
from guardian.lge_process_group import LgeGroupGuard, visible_group_windows
from guardian.windows_backend import WindowsBackend

# Windows exposes COMError dynamically. Keep the parser importable elsewhere.
COM_ERROR = getattr(ctypes, "COMError", OSError)


LABELS = {
    "CONNECTED": ("CONNECTED", "ПІДКЛЮЧЕНО", "POŁĄCZONE"),
    "DISCONNECTED": ("DISCONNECTED", "ВІДКЛЮЧЕНО", "ODŁĄCZONE"),
    "SAFE_DISCONNECTED": (
        "SAFE DISCONNECTED",
        "БЕЗПЕЧНО ВІДКЛЮЧЕНО",
        "BEZPIECZNIE ODŁĄCZONE",
    ),
    "RECONNECTING": ("RECONNECTING", "ВІДНОВЛЕННЯ ЗВ’ЯЗКУ", "PONOWNE POŁĄCZENIE"),
    "OFF": ("OFF", "ВИМКНЕНО", "WYŁ"),
    "ERROR": ("ERROR", "ПОМИЛКА", "BŁĄD"),
    "UNKNOWN": ("UNKNOWN", "НЕВІДОМО"),
}


def ib_state(names):
    """Parse only an exact IB row. Discard any account and balance columns."""
    states = []
    for item in names:
        if not isinstance(item, str):
            return "UNAVAILABLE"
        first, sep, tail = item.partition("|")
        if not sep:
            first, sep, tail = item.partition(":")
        if sep and first.strip() == "IB":
            label = tail.partition("|")[0].strip()
            states.append(
                next(
                    (key for key, values in LABELS.items() if label in values),
                    "UNKNOWN",
                )
            )
    return states[0] if len(states) == 1 else "UNAVAILABLE"


@dataclass(frozen=True)
class Summary:
    """Only a sanitized counter. A summary never proves an IB-specific state."""

    count: str


def combo_summary(ui, combo):
    """Read the collapsed Qt summary without selecting or expanding anything."""
    if combo.CurrentIsPassword:
        raise RuntimeError("UI_PROTECTED")
    types = ui.types
    pattern = combo.GetCurrentPattern(types.UIA_ValuePatternId)
    if not pattern:
        return Summary("UNAVAILABLE")
    value = pattern.QueryInterface(types.IUIAutomationValuePattern).CurrentValue
    match = re.fullmatch(
        r"(?:Брокери|Brokers|Brokerzy):\s*([012]/2)(?:\s*\|[^|\r\n]*)?",
        str(value).strip(),
    )
    return Summary(match[1] if match else "UNAVAILABLE")


def native_owner(hwnd):
    """Resolve the top-level popup owner without sending window messages."""
    user = ctypes.WinDLL("user32", use_last_error=True)
    get_window = user.GetWindow
    get_window.argtypes = [wintypes.HWND, wintypes.UINT]
    get_window.restype = wintypes.HWND
    return get_window(hwnd, 4)  # GW_OWNER


def broker_rows(items, pid, types):
    """Verify the expected three rows before accepting an IB state."""
    if items.Length != 3:
        return "POPUP_ROW_COUNT"
    rows = []
    for index in range(3):
        row = items.GetElement(index)
        if (
            row.CurrentProcessId != pid
            or row.CurrentIsPassword
            or row.CurrentControlType != types.UIA_ListItemControlTypeId
        ):
            return "POPUP_ROW_OWNER"
        rows.append(row.CurrentName)
    if (
        not isinstance(rows[0], str)
        or not isinstance(rows[2], str)
        or not re.fullmatch(
            r"(?:Брокери|Brokers|Brokerzy):\s*[012]/2" r"(?:\s*\|[^|\r\n]*)?",
            rows[0].strip(),
        )
        or re.match(r"^cTrader\s*[:|]", rows[2]) is None
    ):
        return "POPUP_FORMAT"
    return ib_state(rows)


def popup_rows(ui, anchor):
    """Read one owned Qt popup only while the verified broker combo is expanded."""
    if anchor is None:
        return "NO_ANCHOR"
    hwnd, identity, combo_id = anchor
    group = ui.guard
    group.verify()
    pid = group.child.target.pid
    pids = group.parent.target.pid, pid
    windows = visible_group_windows(pids)
    if len(windows) != 2 or (pid, hwnd) not in windows:
        return "WINDOW_COUNT"
    (extra,) = [entry for entry in windows if entry != (pid, hwnd)]
    window_pid, popup = extra
    if window_pid != pid:
        return "POPUP_FOREIGN_PID"
    owner_hwnd = native_owner(popup)
    if owner_hwnd and owner_hwnd != hwnd:
        return "POPUP_OTHER_OWNER"
    types = ui.types

    def expanded_combo():
        root = ui.uia.ElementFromHandle(hwnd)
        if (
            root.CurrentProcessId != pid
            or root.CurrentIsOffscreen
            or root.CurrentAutomationId != MAIN
            or root.CurrentClassName != "MainAppWindow"
            or ui.runtime_id(root) != identity
        ):
            raise RuntimeError("ANCHOR_CHANGED")
        combo_condition = ui.uia.CreatePropertyCondition(
            types.UIA_AutomationIdPropertyId,
            combo_id,
        )
        matches = root.FindAll(types.TreeScope_Descendants, combo_condition)
        if matches.Length != 1:
            return None
        combo = matches.GetElement(0)
        if (
            combo.CurrentProcessId != pid
            or combo.CurrentIsPassword
            or combo.CurrentIsOffscreen
            or combo.CurrentAutomationId != combo_id
            or combo.CurrentControlType != types.UIA_ComboBoxControlTypeId
        ):
            return None
        pattern = combo.GetCurrentPattern(types.UIA_ExpandCollapsePatternId)
        if not pattern:
            return None
        expanded = (
            pattern.QueryInterface(
                types.IUIAutomationExpandCollapsePattern,
            ).CurrentExpandCollapseState
            == 1
        )

        return combo if expanded else None

    box = expanded_combo()
    if not owner_hwnd:
        # No ownership proof for the other window. Read only the pinned
        # main-window box subtree and never bind the second HWND.
        if box is None:
            return "NO_OWNER_COLLAPSED"
        combo_identity = ui.runtime_id(box)
        row_condition = ui.uia.CreatePropertyCondition(
            types.UIA_ControlTypePropertyId,
            types.UIA_ListItemControlTypeId,
        )
        scoped = box.FindAll(types.TreeScope_Descendants, row_condition)
        if scoped.Length != 3:
            return "NO_OWNER_EMPTY" if scoped.Length == 0 else "NO_OWNER_COUNT"
        state = broker_rows(scoped, pid, types)
        group.verify()
        current = expanded_combo()
        if (
            current is None
            or ui.runtime_id(current) != combo_identity
            or visible_group_windows(pids) != windows
            or native_owner(popup)
        ):
            return "POPUP_CHANGED"
        return state
    if box is None:
        return "COMBO_NOT_EXPANDED"
    panel = ui.uia.ElementFromHandle(popup)
    if (
        panel.CurrentProcessId != pid
        or panel.CurrentIsOffscreen
        or panel.CurrentClassName != "QComboBoxPrivateContainer"
    ):
        return "POPUP_CLASS"
    panel_id = ui.runtime_id(panel)
    condition = ui.uia.CreatePropertyCondition(
        types.UIA_ControlTypePropertyId,
        types.UIA_ListItemControlTypeId,
    )
    items = panel.FindAll(types.TreeScope_Descendants, condition)
    state = broker_rows(items, pid, types)
    group.verify()
    if (
        visible_group_windows(pids) != windows
        or native_owner(popup) != hwnd
        or ui.runtime_id(ui.uia.ElementFromHandle(popup)) != panel_id
        or expanded_combo() is None
    ):
        return "POPUP_CHANGED"
    return state


def read_combo(ui, *, verified=None):
    """Read only ListItem names under the pinned sbBrokers control."""
    hwnd, root = ui.root()
    if root.CurrentAutomationId != MAIN or root.CurrentClassName != "MainAppWindow":
        return "UNAVAILABLE"
    identity = ui.runtime_id(root)
    pid = ui.guard.child.target.pid
    types = ui.types

    def controls(element, role):
        condition = ui.uia.CreatePropertyCondition(
            types.UIA_ControlTypePropertyId,
            role,
        )
        elements = element.FindAll(types.TreeScope_Descendants, condition)
        if elements.Length > 32:
            raise RuntimeError("UI_LIMIT")
        for index in range(elements.Length):
            node = elements.GetElement(index)
            if node.CurrentProcessId != pid or node.CurrentControlType != role:
                raise RuntimeError("UI_OWNER")
            yield node

    combos = [
        node
        for node in controls(root, types.UIA_ComboBoxControlTypeId)
        if node.CurrentAutomationId.split(".")[-1] == "sbBrokers"
        and not node.CurrentIsOffscreen
    ]
    if len(combos) != 1:
        return "UNAVAILABLE"

    def labels():
        for item in controls(combos[0], types.UIA_ListItemControlTypeId):
            if item.CurrentIsPassword:
                raise RuntimeError("UI_PROTECTED")
            yield item.CurrentName

    rows = list(labels())
    state = ib_state(rows) if rows else combo_summary(ui, combos[0])
    current, node = ui.root()
    if current != hwnd or ui.runtime_id(node) != identity:
        return "UNAVAILABLE"
    if verified is not None:
        verified((hwnd, identity, combos[0].CurrentAutomationId))
    return state


def local(raw):
    """Normalize IPv4-mapped IPv6 addresses and accept only loopback."""
    addr = ipaddress.ip_address(raw)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped:
        addr = addr.ipv4_mapped
    return addr if addr.is_loopback else None


def decode(raw, family, port, owners):
    """Extract only relevant ESTABLISHED rows from MIB_TCP[6]ROW_OWNER_PID."""
    if family == socket.AF_INET:
        size, width, state, client, server, pid = 24, 4, 0, 4, 12, 20
    elif family == socket.AF_INET6:
        size, width, state, client, server, pid = 56, 16, 48, 0, 24, 52
    else:
        raise ValueError("FAMILY")
    (count,) = struct.unpack_from("<I", raw)
    if len(raw) < 4 + count * size:
        raise ValueError("TABLE_SHORT")
    port_offset = 4 if width == 4 else 20
    rows = []
    for i in range(count):
        base = 4 + i * size
        (owner,) = struct.unpack_from("<I", raw, base + pid)
        if owner not in owners or struct.unpack_from("<I", raw, base + state)[0] != 5:
            continue
        left, right = base + client, base + server
        (lp,) = struct.unpack_from("!H", raw, left + port_offset)
        (rp,) = struct.unpack_from("!H", raw, right + port_offset)
        if port not in (lp, rp):
            continue
        a = local(raw[left : left + width])
        b = local(raw[right : right + width])
        if a and b and lp and rp and lp != rp:
            rows.append((owner, a, lp, b, rp))
    return rows


def tcp_rows(port, owners):
    """Read Windows IP Helper tables with bounded retries for resizing."""
    query = ctypes.WinDLL("iphlpapi").GetExtendedTcpTable
    query.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(wintypes.DWORD),
        wintypes.BOOL,
        wintypes.DWORD,
        ctypes.c_int,
        wintypes.DWORD,
    ]
    query.restype = wintypes.DWORD
    rows = []
    for family in (socket.AF_INET, socket.AF_INET6):
        size = wintypes.DWORD(4)
        for _ in range(5):
            if not 4 <= size.value <= 32 * 1024 * 1024:
                raise ValueError("TABLE_SIZE")
            buf = ctypes.create_string_buffer(size.value)
            code = query(buf, ctypes.byref(size), False, family, 5, 0)
            if code == 122:
                continue
            if code:
                raise OSError("TABLE_QUERY")
            rows.extend(decode(buf.raw[: size.value], family, port, owners))
            break
        else:
            raise OSError("TABLE_UNSTABLE")
    return rows


def endpoints(rows, gui, broker, port):
    """Require matching opposite endpoints in the same table observation."""
    clients = {
        (a, lp, b, rp) for pid, a, lp, b, rp in rows if pid == gui and rp == port
    }
    servers = {
        (b, rp, a, lp) for pid, a, lp, b, rp in rows if pid == broker and lp == port
    }
    if clients != servers:
        return None
    return clients


@dataclass(frozen=True)
class Evidence:
    """Sanitized output for one observation."""

    state: str
    ui: str = "UNAVAILABLE"
    tcp: str = "UNKNOWN"
    summary: str = "-"

    def line(self):
        return (
            f"TEST_ONLY {self.state} IB_UI={self.ui} TCP={self.tcp} "
            f"SUMMARY={self.summary} ACTIONS=0 BROKER_REQUESTS=0"
        )


class LinkProbe:
    """Require stable snapshots across the same pinned identities."""

    def __init__(self, group, permit, ui, *, reader=tcp_rows):
        self.group = group
        self.permit = permit
        self.ui = ui
        self.reader = reader
        self.previous = None
        self.anchor = None
        self.detail = "NO_UI"

    def pin(self, anchor):
        """Record only validated main-window and combo identifiers."""
        self.anchor = anchor

    def read_status(self):
        """Handle a separate Qt popup only in this passive TEST_ONLY reader."""
        try:
            value = read_combo(self.ui, verified=self.pin)
        except RuntimeError as exc:
            if str(exc) != "LGE_WINDOW_AMBIGUOUS":
                self.detail = "ROOT_OR_CONTROL_CHANGED"
                return "UNAVAILABLE"
            self.detail = "EXTRA_WINDOW"
            value = popup_rows(self.ui, self.anchor)
            if value in {
                "NO_ANCHOR",
                "WINDOW_COUNT",
                "POPUP_FOREIGN_PID",
                "POPUP_OTHER_OWNER",
                "NO_OWNER_COLLAPSED",
                "NO_OWNER_EMPTY",
                "NO_OWNER_COUNT",
                "COMBO_NOT_EXPANDED",
                "POPUP_CLASS",
                "POPUP_ROW_COUNT",
                "POPUP_ROW_OWNER",
                "POPUP_FORMAT",
                "POPUP_CHANGED",
            }:
                self.detail = value
                return "UNAVAILABLE"
            self.detail = "POPUP_IB" if value != "UNAVAILABLE" else "POPUP_NO_IB"
            return value
        if isinstance(value, Summary):
            self.detail = "SUMMARY_ONLY"
        elif value == "UNAVAILABLE":
            self.detail = "COMBO_OR_ROW_MISSING"
        else:
            self.detail = "SCOPED_IB"
        return value

    def sample(self):
        previous, self.previous = self.previous, None
        self.group.verify()
        if self.permit() is not True:
            return Evidence("BROKER_UNVERIFIED")
        gui = self.group.child.target.pid
        broker = self.permit.guard.target.pid
        port = self.permit.port

        def observe():
            return endpoints(self.reader(port, {gui, broker}), gui, broker, port)

        before = observe()
        try:
            self.detail = "UI_READ_FAILED"
            label = self.read_status()
        except (OSError, RuntimeError, ValueError, AttributeError, COM_ERROR):
            self.detail = "UI_READ_FAILED"
            label = "UNAVAILABLE"
        summary = "-"
        if isinstance(label, Summary):
            summary = label.count
            label = "UNAVAILABLE"
        after = observe()
        self.group.verify()
        if self.permit() is not True:
            return Evidence("BROKER_UNVERIFIED")
        if before is None or before != after:
            return Evidence("LGE_LINK_UNVERIFIED", label, "UNSTABLE", summary)
        evidence = (frozenset(after), label, summary, self.detail)
        self.previous = evidence
        tcp = "ESTABLISHED" if after else "ABSENT"
        if evidence != previous:
            return Evidence("LGE_LINK_UNVERIFIED", label, tcp, summary)
        if after and label == "CONNECTED":
            return Evidence("LGE_IB_LINK_OBSERVED", label, tcp, summary)
        if not after and label in ("OFF", "DISCONNECTED", "SAFE_DISCONNECTED"):
            return Evidence("LGE_IB_OFFLINE_OBSERVED", label, tcp, summary)
        return Evidence("LGE_LINK_UNVERIFIED", label, tcp, summary)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--lge-path", required=True)
    parser.add_argument("--broker-path", required=True)
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--confirm-paper-ready", action="store_true", required=True)
    parser.add_argument("--samples", type=int, default=5, choices=range(2, 61))
    args = parser.parse_args(argv)
    if (
        ntpath.basename(args.broker_path).lower() not in ("tws.exe", "ibgateway.exe")
        or not 1 <= args.port <= 65535
    ):
        parser.error("Invalid Paper path or port")
    try:
        backend = WindowsBackend(
            [
                args.lge_path,
                args.broker_path,
                r"C:\Jts\tws.exe",
                r"C:\Jts\ibgateway.exe",
            ],
        )
        monitor = LgeMonitor(args.lge_path, backend=backend)
        permit = PaperPermit(monitor, args.broker_path, args.port)
        if permit() is not True:
            print(Evidence("BROKER_UNVERIFIED").line())
            return 2
        group = LgeGroupGuard(backend, monitor.path, api=monitor.api)
        probe = LinkProbe(group, permit, LgeUIA(group))
        result = probe.sample()
        print(result.line(), f"DETAIL={probe.detail}", flush=True)
        for _ in range(1, args.samples):
            if result.state == "BROKER_UNVERIFIED":
                return 2
            time.sleep(1.0)
            result = probe.sample()
            print(result.line(), f"DETAIL={probe.detail}", flush=True)
        if result.state == "BROKER_UNVERIFIED":
            return 2
        return 0 if result.state == "LGE_IB_LINK_OBSERVED" else 1
    except KeyboardInterrupt:
        print("TEST_ONLY STOPPED NO_ACTION")
        return 130
    except Exception as exc:  # noqa: BLE001
        print(f"TEST_ONLY LGE_LINK_UNVERIFIED ERROR={type(exc).__name__} NO_ACTION")
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
