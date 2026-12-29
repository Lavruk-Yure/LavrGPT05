"""G07-05B-05H-06-06-01 TEST_ONLY. Synthetic Paper link evidence.

Feed binary Windows owner tables and a small fake UIA tree to the diagnostic.
Check PID, direction, IP families, stable evidence and sanitized output.
No native process, UI action, TCP request or broker connection is required.
"""

import io
import socket
import struct
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian import lge_ib_link_test_only as link


def table(ip, left, right, owner, state=5):
    """One Windows TCP owner row on a loopback address."""
    if len(ip) == 4:
        row = struct.pack("<I", state) + ip + struct.pack("!Hxx", left)
        row += ip + struct.pack("!Hxx", right) + struct.pack("<I", owner)
    else:
        row = ip + struct.pack("!IHxx", 0, left)
        row += ip + struct.pack("!IHxx", 0, right) + struct.pack("<II", state, owner)
    return struct.pack("<I", 1) + row


class Tables(unittest.TestCase):
    def test_ipv4_and_ipv6(self):
        for ip, family in (
            (b"\x7f\0\0\1", socket.AF_INET),
            (bytes(15) + b"\1", socket.AF_INET6),
            (bytes(10) + b"\xff\xff\x7f\0\0\1", socket.AF_INET6),
        ):
            with self.subTest(family=family):
                a = link.decode(table(ip, 53111, 4002, 81), family, 4002, {81, 82})
                b = link.decode(table(ip, 4002, 53111, 82), family, 4002, {81, 82})
                self.assertEqual(len(link.endpoints(a + b, 81, 82, 4002)), 1)

    def test_non_established_or_remote_or_wrong_owner(self):
        for ip, pid, state, port in (
            (b"\x7f\0\0\1", 81, 2, 4002),
            (b"\x7f\0\0\1", 71, 5, 4002),
            (b"\x7f\0\0\1", 81, 5, 7497),
            (b"\xc0\0\2\1", 81, 5, 4002),
        ):
            data = table(ip, 51001, port, pid, state)
            self.assertEqual(link.decode(data, socket.AF_INET, 4002, {81}), [])

    def test_short_table(self):
        with self.assertRaises(ValueError):
            link.decode(struct.pack("<I", 3), socket.AF_INET6, 4002, {81})

    def test_mismatched_endpoints(self):
        self.assertIsNone(
            link.endpoints(
                [(81, "a", 51001, "b", 4002), (82, "b", 4002, "a", 51002)],
                81,
                82,
                4002,
            )
        )

    def test_other_client_alone_is_not_lge(self):
        self.assertIsNone(link.endpoints([(82, "b", 4002, "a", 51002)], 81, 82, 4002))


class Labels(unittest.TestCase):
    def test_supported_languages(self):
        for label in ("CONNECTED", "ПІДКЛЮЧЕНО", "POŁĄCZONE"):
            self.assertEqual(link.ib_state(["IB: " + label]), "CONNECTED")

    def test_no_substring_match(self):
        for name in (
            "IB: DISCONNECTED",
            "IB: SAFE DISCONNECTED",
            "IB: НЕ ПІДКЛЮЧЕНО",
            "IB: CONNECTED?",
            "IBKR: CONNECTED",
            "IB: RECONNECTING",
        ):
            self.assertNotEqual(link.ib_state([name]), "CONNECTED")

    def test_aggregate_or_other_broker(self):
        self.assertEqual(
            link.ib_state(
                ["Brokers: 2/2 | Active: IB", "cTrader: CONNECTED"],
            ),
            "UNAVAILABLE",
        )

    def test_duplicate(self):
        self.assertEqual(link.ib_state(["IB: CONNECTED"] * 2), "UNAVAILABLE")

    def test_columns_are_discarded(self):
        value = link.ib_state(["IB   | ПІДКЛЮЧЕНО  | private | private"])
        self.assertEqual(value, "CONNECTED")
        self.assertNotIn("private", link.Evidence("OBS", value).line())


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.group = Mock()
        self.group.child.target.pid = 81
        self.permit = Mock(return_value=True, port=4002)
        self.permit.guard.target.pid = 82
        self.pair = [(81, "a", 52111, "b", 4002), (82, "b", 4002, "a", 52111)]
        self.reader = Mock(return_value=self.pair)
        self.ui = Mock()
        self.label = self.enterContext(
            patch.object(
                link,
                "read_combo",
                return_value="CONNECTED",
            )
        )
        self.probe = link.LinkProbe(
            self.group,
            self.permit,
            self.ui,
            reader=self.reader,
        )

    def test_two_samples_with_double_inventory(self):
        self.assertEqual(self.probe.sample().state, "LGE_LINK_UNVERIFIED")
        self.assertEqual(self.probe.sample().state, "LGE_IB_LINK_OBSERVED")
        self.assertEqual(self.reader.call_count, 4)
        self.reader.assert_called_with(4002, {81, 82})
        self.assertEqual(self.group.verify.call_count, 4)
        self.assertEqual(self.permit.call_count, 4)

    def test_no_tcp_with_stale_ui(self):
        self.reader.return_value = []
        self.probe.sample()
        self.assertEqual(self.probe.sample().state, "LGE_LINK_UNVERIFIED")

    def test_tcp_without_ib_ui(self):
        self.label.return_value = "UNAVAILABLE"
        self.probe.sample()
        result = self.probe.sample()
        self.assertEqual(result.tcp, "ESTABLISHED")
        self.assertEqual(result.state, "LGE_LINK_UNVERIFIED")

    def test_explicit_offline(self):
        self.label.return_value = "DISCONNECTED"
        self.reader.return_value = []
        self.probe.sample()
        self.assertEqual(self.probe.sample().state, "LGE_IB_OFFLINE_OBSERVED")

    def test_non_matching_ui_and_tcp(self):
        self.label.return_value = "DISCONNECTED"
        self.probe.sample()
        self.assertEqual(self.probe.sample().state, "LGE_LINK_UNVERIFIED")

    def test_change_during_read(self):
        self.reader.side_effect = [self.pair, []]
        self.assertEqual(self.probe.sample().tcp, "UNSTABLE")

    def test_change_between_samples(self):
        self.probe.sample()
        self.reader.return_value = [
            (81, "a", 52112, "b", 4002),
            (82, "b", 4002, "a", 52112),
        ]
        self.assertEqual(self.probe.sample().state, "LGE_LINK_UNVERIFIED")

    def test_lost_broker_resets_evidence(self):
        self.probe.sample()
        self.permit.side_effect = [True, False, True, True]
        self.assertEqual(self.probe.sample().state, "BROKER_UNVERIFIED")
        self.assertEqual(self.probe.sample().state, "LGE_LINK_UNVERIFIED")

    def test_reader_error_revokes_previous(self):
        self.probe.sample()
        self.reader.side_effect = PermissionError("private")
        with self.assertRaises(PermissionError):
            self.probe.sample()
        self.assertIsNone(self.probe.previous)

    def test_identity_lost_at_end(self):
        self.group.verify.side_effect = [None, RuntimeError("IDENTITY_CHANGED")]
        with self.assertRaises(RuntimeError):
            self.probe.sample()
        self.assertIsNone(self.probe.previous)

    def test_cli_redacts_error(self):
        output = io.StringIO()
        with (
            redirect_stdout(output),
            patch.object(
                link,
                "WindowsBackend",
                side_effect=OSError("private"),
            ),
        ):
            code = link.main(
                [
                    "--lge-path",
                    "LGE.exe",
                    "--broker-path",
                    "tws.exe",
                    "--port",
                    "4002",
                    "--confirm-paper-ready",
                ]
            )
        self.assertEqual(code, 2)
        self.assertNotIn("private", output.getvalue())


class ComboTests(unittest.TestCase):
    @staticmethod
    def tree(*, owner=81, protected=False):
        def nodes(*items):
            return SimpleNamespace(Length=len(items), GetElement=items.__getitem__)

        ui = Mock()
        ui.guard.child.target.pid = 81
        ui.types.UIA_ComboBoxControlTypeId = 1
        ui.types.UIA_ListItemControlTypeId = 2
        combo = Mock(
            CurrentAutomationId="Main.sbBrokers",
            CurrentProcessId=81,
            CurrentControlType=1,
            CurrentIsOffscreen=False,
        )
        item = Mock(
            CurrentProcessId=owner,
            CurrentIsPassword=protected,
            CurrentControlType=2,
            CurrentName="IB: CONNECTED",
        )
        combo.FindAll.return_value = nodes(item)
        root = Mock(CurrentAutomationId=link.MAIN, CurrentClassName="MainAppWindow")
        root.FindAll.return_value = nodes(combo)
        ui.root.return_value = (77, root)
        ui.runtime_id.return_value = (44,)
        return ui

    def test_scoped_read(self):
        self.assertEqual(link.read_combo(self.tree()), "CONNECTED")

    def test_foreign_or_password_control(self):
        for ui in (self.tree(owner=93), self.tree(protected=True)):
            with self.assertRaises(RuntimeError):
                link.read_combo(ui)

    def test_changed_window(self):
        ui = self.tree()
        ui.runtime_id.side_effect = [(44,), (55,)]
        self.assertEqual(link.read_combo(ui), "UNAVAILABLE")


class LastSampleTests(unittest.TestCase):
    """Check CLI exit codes and early termination on synthetic samples."""

    def exercise(self, states, expected, count):
        output = io.StringIO()
        with (
            redirect_stdout(output),
            patch.object(link, "WindowsBackend"),
            patch.object(link, "LgeMonitor"),
            patch.object(link, "PaperPermit", return_value=Mock(return_value=True)),
            patch.object(link, "LgeGroupGuard"),
            patch.object(link, "LgeUIA"),
            patch.object(link, "LinkProbe") as factory,
            patch.object(link.time, "sleep") as pause,
        ):
            sample = factory.return_value.sample
            sample.side_effect = [link.Evidence(state) for state in states]
            code = link.main(
                [
                    "--lge-path",
                    "LGE.exe",
                    "--broker-path",
                    "tws.exe",
                    "--port",
                    "4002",
                    "--confirm-paper-ready",
                    "--samples",
                    "3",
                ]
            )
        self.assertEqual(code, expected, output.getvalue())
        self.assertEqual(sample.call_count, count)
        self.assertEqual(pause.call_count, count - 1)
        self.assertEqual(len(output.getvalue().splitlines()), count)

    def test_final_positive(self):
        self.exercise(["LGE_LINK_UNVERIFIED"] * 2 + ["LGE_IB_LINK_OBSERVED"], 0, 3)

    def test_final_uncertain(self):
        self.exercise(["LGE_IB_LINK_OBSERVED"] * 2 + ["LGE_LINK_UNVERIFIED"], 1, 3)

    def test_first_broker_failure(self):
        self.exercise(["BROKER_UNVERIFIED"], 2, 1)

    def test_mid_run_broker_failure(self):
        self.exercise(["LGE_IB_LINK_OBSERVED", "BROKER_UNVERIFIED"], 2, 2)


class SummaryTests(unittest.TestCase):
    """Verify read-only Qt summary fallback and exact IB evidence precedence."""

    @staticmethod
    def collapsed(value):
        ui = ComboTests.tree()
        combo = ui.root.return_value[1].FindAll.return_value.GetElement(0)
        combo.FindAll.return_value.Length = 0
        combo.CurrentIsPassword = False
        pattern = combo.GetCurrentPattern.return_value
        pattern.QueryInterface.return_value.CurrentValue = value
        return ui

    def test_ukrainian_summary(self):
        ui = self.collapsed("Брокери: 2/2 | Активний: CTRADER")
        self.assertEqual(link.read_combo(ui), link.Summary("2/2"))

    def test_only_counter_survives(self):
        ui = self.collapsed("Brokers: 1/2 | Active: private")
        self.assertEqual(link.read_combo(ui), link.Summary("1/2"))

    def test_unknown_counter(self):
        ui = self.collapsed("IB: CONNECTED | private")
        self.assertEqual(link.read_combo(ui), link.Summary("UNAVAILABLE"))

    def test_missing_pattern(self):
        ui = self.collapsed("Brokers: 2/2")
        combo = ui.root.return_value[1].FindAll.return_value.GetElement(0)
        combo.GetCurrentPattern.return_value = None
        self.assertEqual(link.read_combo(ui), link.Summary("UNAVAILABLE"))

    def test_summary_cannot_authorize(self):
        group = Mock()
        group.child.target.pid = 81
        permit = Mock(return_value=True, port=4002)
        permit.guard.target.pid = 82
        pair = [(81, "a", 52111, "b", 4002), (82, "b", 4002, "a", 52111)]
        ui = self.collapsed("Брокери: 2/2 | Активний: CTRADER")
        probe = link.LinkProbe(group, permit, ui, reader=Mock(return_value=pair))
        probe.sample()
        result = probe.sample()
        self.assertEqual(result.state, "LGE_LINK_UNVERIFIED")
        self.assertEqual(result.ui, "UNAVAILABLE")
        self.assertEqual(result.tcp, "ESTABLISHED")
        self.assertIn("SUMMARY=2/2", result.line())
        self.assertNotIn("CTRADER", result.line())

    def test_protected_combo(self):
        ui = self.collapsed("Brokers: 2/2")
        combo = ui.root.return_value[1].FindAll.return_value.GetElement(0)
        combo.CurrentIsPassword = True
        with self.assertRaises(RuntimeError):
            link.read_combo(ui)
        combo.GetCurrentPattern.assert_not_called()


class PopupTests(unittest.TestCase):
    """Synthetic Qt popup with a verified owner and three rows."""

    def setUp(self):
        self.ui = ComboTests.tree()
        self.ui.guard.parent.target.pid = 80
        self.root = self.ui.root.return_value[1]
        self.root.CurrentProcessId = 81
        self.root.CurrentIsOffscreen = False
        self.combo = self.root.FindAll.return_value.GetElement(0)
        self.combo.CurrentIsPassword = False
        pattern = self.combo.GetCurrentPattern.return_value
        pattern.QueryInterface.return_value.CurrentExpandCollapseState = 1
        self.panel = Mock(
            CurrentProcessId=81,
            CurrentIsOffscreen=False,
            CurrentClassName="QComboBoxPrivateContainer",
        )
        self.ui.uia.ElementFromHandle.side_effect = {77: self.root, 78: self.panel}.get
        self.nodes = [
            Mock(
                CurrentProcessId=81,
                CurrentIsPassword=False,
                CurrentControlType=2,
                CurrentName=text,
            )
            for text in (
                "Брокери: 2/2",
                "IB | ПІДКЛЮЧЕНО | private",
                "cTrader: CONNECTED",
            )
        ]
        self.panel.FindAll.return_value = SimpleNamespace(
            Length=3,
            GetElement=self.nodes.__getitem__,
        )
        self.anchor = (77, (44,), "Main.sbBrokers")
        self.windows = self.enterContext(
            patch.object(
                link,
                "visible_group_windows",
                return_value=((81, 77), (81, 78)),
            )
        )
        self.owner = self.enterContext(
            patch.object(link, "native_owner", return_value=77),
        )

    def read(self):
        return link.popup_rows(self.ui, self.anchor)

    def test_exact_ib_row(self):
        self.assertEqual(self.read(), "CONNECTED")

    def test_no_anchor(self):
        self.assertEqual(link.popup_rows(self.ui, None), "NO_ANCHOR")

    def test_wrong_owner(self):
        self.owner.return_value = 97
        self.assertEqual(self.read(), "POPUP_OTHER_OWNER")
        self.panel.FindAll.assert_not_called()

    def test_collapsed(self):
        pattern = self.combo.GetCurrentPattern.return_value
        pattern.QueryInterface.return_value.CurrentExpandCollapseState = 0
        self.assertEqual(self.read(), "COMBO_NOT_EXPANDED")
        self.panel.FindAll.assert_not_called()

    def test_foreign_popup(self):
        self.panel.CurrentProcessId = 96
        self.assertEqual(self.read(), "POPUP_CLASS")

    def test_foreign_row(self):
        self.nodes[1].configure_mock(CurrentProcessId=97)
        self.assertEqual(self.read(), "POPUP_ROW_OWNER")

    def test_protected_row(self):
        self.nodes[1].configure_mock(CurrentIsPassword=True)
        self.assertEqual(self.read(), "POPUP_ROW_OWNER")

    def test_more_windows(self):
        self.windows.return_value = ((81, 77), (81, 78), (81, 79))
        self.assertEqual(self.read(), "WINDOW_COUNT")

    def test_popup_closed(self):
        self.windows.side_effect = [((81, 77), (81, 78)), ((81, 77),)]
        self.assertEqual(self.read(), "POPUP_CHANGED")

    def test_missing_rows(self):
        self.panel.FindAll.return_value.Length = 0
        self.assertEqual(self.read(), "POPUP_ROW_COUNT")

    def test_other_combo(self):
        self.nodes[0].configure_mock(CurrentName="Active: IB")
        self.assertEqual(self.read(), "POPUP_FORMAT")

    def test_realistic_transition(self):
        probe = link.LinkProbe(self.ui.guard, Mock(), self.ui)
        self.assertEqual(probe.read_status(), "CONNECTED")
        self.ui.root.side_effect = RuntimeError("LGE_WINDOW_AMBIGUOUS")
        self.nodes[1].configure_mock(CurrentName="IB: DISCONNECTED")
        self.assertEqual(probe.read_status(), "DISCONNECTED")
        self.assertEqual(probe.detail, "POPUP_IB")

    def test_foreign_pid_is_rejected_before_owner_lookup(self):
        self.windows.return_value = ((81, 77), (80, 78))
        self.assertEqual(self.read(), "POPUP_FOREIGN_PID")
        self.owner.assert_not_called()

    def test_ownerless_collapsed(self):
        self.owner.return_value = None
        pattern = self.combo.GetCurrentPattern.return_value
        pattern.QueryInterface.return_value.CurrentExpandCollapseState = 0
        self.assertEqual(self.read(), "NO_OWNER_COLLAPSED")
        self.panel.FindAll.assert_not_called()

    def test_ownerless_empty_list(self):
        self.owner.return_value = None
        self.combo.FindAll.return_value.Length = 0
        self.assertEqual(self.read(), "NO_OWNER_EMPTY")
        self.panel.FindAll.assert_not_called()

    def test_ownerless_only_pinned_subtree(self):
        self.owner.return_value = None
        self.combo.FindAll.return_value = self.panel.FindAll.return_value
        self.assertEqual(self.read(), "CONNECTED")
        self.panel.FindAll.assert_not_called()
        for call in self.ui.uia.ElementFromHandle.call_args_list:
            self.assertEqual(call.args, (77,))

    def test_ownerless_changed_during_read(self):
        self.owner.side_effect = [None, 99]
        self.combo.FindAll.return_value = self.panel.FindAll.return_value
        self.assertEqual(self.read(), "POPUP_CHANGED")

    def test_ownerless_single_row(self):
        self.owner.return_value = None
        self.combo.FindAll.return_value.Length = 1
        self.assertEqual(self.read(), "NO_OWNER_COUNT")
        self.panel.FindAll.assert_not_called()


class NativeFailureTests(unittest.TestCase):
    """Preserve passive transport evidence when the UIA provider fails."""

    def test_windows_com_failure(self):
        import ctypes
        error = getattr(ctypes, 'COMError', None)
        if error is None:
            self.assertIs(link.COM_ERROR, OSError)
            return
        self.assertIs(link.COM_ERROR, error)
        group = Mock()
        group.child.target.pid = 81
        permit = Mock(return_value=True, port=4002)
        permit.guard.target.pid = 82
        pair = [(81, 'a', 52111, 'b', 4002), (82, 'b', 4002, 'a', 52111)]
        probe = link.LinkProbe(group, permit, Mock(), reader=Mock(return_value=pair))
        failure = error(-2147467259, 'private', (None, None, None, 0, None))
        with patch.object(link, 'read_combo', side_effect=failure):
            probe.sample()
            result = probe.sample()
        self.assertEqual(result.state, 'LGE_LINK_UNVERIFIED')
        self.assertEqual(result.ui, 'UNAVAILABLE')
        self.assertEqual(result.tcp, 'ESTABLISHED')
        self.assertEqual(probe.detail, 'UI_READ_FAILED')
        self.assertNotIn('private', result.line())
