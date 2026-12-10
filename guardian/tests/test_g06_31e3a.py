"""G06-31E3A: контракт TWS observation worker, без native дій."""

import os
import sys
import unittest
from contextlib import nullcontext
from unittest.mock import Mock, patch

from guardian.auth_state_machine import Observation
from guardian.process_identity import NativeIdentity
from guardian.process_monitor import ProcessIdentity
from guardian.tws_native_recovery import NativeTwsRecoveryAdapter, observe_window
from guardian.tws_form import Control
from guardian.tests.test_g06_30b10 import FakeJAB, node

PATH = r"C:\Jts\tws.exe"
MODULE = "guardian.tws_native_recovery"


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.owner = NativeIdentity(os.getpid(), sys.executable, 2, 11, b"sid")
        self.target = NativeIdentity(42, PATH, 2, 12, b"sid")
        self.api = Mock()
        self.api.read.side_effect = self.read_identity
        self.backend = Mock(session_id=2, children=[])
        self.backend.snapshot.return_value = [ProcessIdentity(42, PATH, 2)]
        self.fence = Mock()
        self.fence.pending.return_value = False
        self.runner = Mock(return_value=Observation.LOGIN)
        self.adapter = NativeTwsRecoveryAdapter(
            self.backend, PATH, self.fence, api=self.api, runner=self.runner,
        )

    def read_identity(self, pid):
        if pid == self.owner.pid:
            return self.owner
        if pid == self.target.pid:
            return self.target
        raise OSError("missing")

    def test_tws_worker_contract(self):
        guard = self.adapter.bind(42)
        self.assertEqual(guard.profile, "TWS")
        self.assertEqual(self.adapter.observe(guard), Observation.LOGIN)
        command = self.runner.call_args.args[0]
        self.assertIn(MODULE, command)
        self.assertIn("--owner-created", command)
        self.assertNotIn("sid", str(command))
        self.backend.start.assert_not_called()

    def test_identity_changed_blocks(self):
        guard = self.adapter.bind(42)
        self.target = NativeIdentity(42, PATH, 2, 99, b"sid")
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            self.adapter.observe(guard)
        self.runner.assert_not_called()

    def test_submit_disabled(self):
        with self.assertRaisesRegex(RuntimeError, "NATIVE_SUBMISSION"):
            self.adapter.submit(self.adapter.bind(42), Mock())
        self.runner.assert_not_called()

    def test_external_not_owned(self):
        self.assertFalse(self.adapter.launched_here(self.adapter.bind(42)))


class ObservationTests(unittest.TestCase):
    def setUp(self):
        self.api = Mock()
        self.verify = Mock(return_value=frozenset({100}))

    def test_native_tree_model_ready_cycle(self):
        bridge = FakeJAB()
        self.assertEqual(observe_window(bridge, bridge.verify), Observation.CONNECTED)
        self.assertEqual(bridge.clicks, ["DATA", "Close"])
        self.assertEqual(bridge.outstanding, 0)

    def test_native_tree_model_login(self):
        bridge = FakeJAB()
        paper = node("toggle button", "Paper Trading", action=True)
        live = node("toggle button", "Live Trading", action=True)
        login = node("push button", "Paper Log In", action=True)
        user = node("text", "")
        password = node("password text", "")
        base = "showing,visible,enabled,focusable"
        paper.states_en_US = (base + ",checked").encode("utf-16-le")
        live.states_en_US = base.encode("utf-16-le")
        login.states_en_US = "showing,visible,focusable".encode("utf-16-le")
        for field in (user, password):
            field.states_en_US = (base + ",editable").encode("utf-16-le")
        bridge.main = node("frame", "", (paper, live, login, user, password))
        self.assertEqual(observe_window(bridge, bridge.verify), Observation.LOGIN)
        self.assertEqual(bridge.clicks, [])
        self.assertEqual(bridge.outstanding, 0)

    def test_multiple_windows_unknown(self):
        self.verify.return_value = frozenset({100, 101})
        self.assertEqual(observe_window(self.api, self.verify), Observation.UNKNOWN)
        self.api.root.assert_not_called()

    def test_paper_login_no_click(self):
        states = frozenset({"enabled", "focusable", "visible", "showing"})
        controls = (
            Control("Paper Trading", "toggle button", states | {"checked"}),
            Control("Live Trading", "toggle button", states),
            Control("Paper Log In", "push button", states - {"enabled"}),
        )
        fields = (("text", True), ("password text", True))
        with patch(f"{MODULE}.ready.scan", return_value=nullcontext(
            (1, (), frozenset(), ()),
        )), patch(f"{MODULE}.read_login", return_value=(controls, fields)), patch(
            f"{MODULE}.ready.probe",
        ) as probe:
            self.assertEqual(observe_window(self.api, self.verify), Observation.LOGIN)
            probe.assert_not_called()
        self.api.click.assert_not_called()

    def test_unknown_form_no_click(self):
        with patch(f"{MODULE}.ready.scan", return_value=nullcontext(
            (1, (), frozenset(), ()),
        )), patch(f"{MODULE}.read_login", return_value=((), ())):
            self.assertEqual(observe_window(self.api, self.verify), Observation.UNKNOWN)
        self.api.click.assert_not_called()

    def test_connected_disconnected(self):
        markers = frozenset({"simulated trading", "mosaic", "new window"})
        for status, expected in (("connected", Observation.CONNECTED),
                                 ("disconnected", Observation.DISCONNECTED)):
            with self.subTest(status=status), patch(
                f"{MODULE}.ready.scan", return_value=nullcontext((1, (), markers, ())),
            ), patch(f"{MODULE}.ready.probe", return_value=status) as probe:
                self.assertEqual(observe_window(self.api, self.verify), expected)
                probe.assert_called_once()

    def test_probe_failure_propagates(self):
        markers = frozenset({"simulated trading", "mosaic", "new window"})
        with patch(f"{MODULE}.ready.scan", return_value=nullcontext(
            (1, (), markers, ()),
        )), patch(f"{MODULE}.ready.probe", side_effect=RuntimeError("unknown")):
            with self.assertRaisesRegex(RuntimeError, "unknown"):
                observe_window(self.api, self.verify)


if __name__ == "__main__":
    unittest.main()
