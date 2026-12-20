"""G07-05B-05G-69 TEST_ONLY. Взаємне виключення TWS та IB Gateway."""

import ctypes
import os
import unittest
from contextlib import contextmanager, nullcontext
from pathlib import Path
from unittest.mock import Mock, patch
from uuid import uuid4

from PySide6.QtWidgets import QApplication

from guardian import paper_gui_acceptance as paper
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent
from guardian.guardian_gui import GuardianWindow
from guardian.process_monitor import ProcessIdentity
from guardian.recovery_native_session import GATEWAY, TWS
from guardian.tests.test_g07_05b03d3 import session
from guardian.tests.test_g07_05b04 import PATHS

PAIRS = ((GATEWAY, TWS), (TWS, GATEWAY))


class BrokerWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    @contextmanager
    def window_for(self, name):
        with patch.object(GuardianWindow, "refresh"), patch.object(
            GuardianWindow,
            "setup_tray",
        ):
            window = GuardianWindow(
                PATHS,
                "TEST_ONLY",
                4002,
                Mock(),
                Mock(),
                Path("fixture.conf"),
                test_recovery_factory=Mock(),
                native_test_profile=name,
            )
        try:
            window.recovery_timer.stop()
            window.table.selectRow(list(PATHS).index(name))
            window.session.put(name, bytearray(b"user"), bytearray(b"fixture"))
            with patch.object(window.recovery, "run") as run:
                yield window, run
        finally:
            window.status_refresh.close()
            window.session.close()
            window.deleteLater()

    def test_stop_with_external_process_blocks_until_absent(self):
        for name, other in PAIRS:
            with self.subTest(name=name), self.window_for(name) as (window, run):
                self.assertEqual(window.session.intents[other], Intent.STOP)
                window.results = [(other, "PRESENT", 45, None)]
                window.update_view()
                self.assertFalse(window.run_button.isEnabled())
                self.assertIn(other, window.run_button.toolTip())
                window.request_run()
                run.assert_not_called()
                window.results = [(other, "ABSENT", None, None)]
                window.update_view()
                self.assertTrue(window.run_button.isEnabled())
                window.run_button.click()
                run.assert_called_once_with(name, window.profiles)

    def test_uncertain_status_denies_run(self):
        for name, other in PAIRS:
            with self.window_for(name) as (window, run):
                absent = (other, "ABSENT", None, None)
                for rows in (
                    None,
                    [],
                    [absent, absent],
                    [(other, "CONFLICT", 4, None)],
                    [(other, "UNKNOWN", None, None)],
                    [(other, "NOT_CONFIGURED", None, None)],
                    [(other, "ABSENT", 8, None)],
                ):
                    window.results = rows
                    window.update_view()
                    self.assertFalse(window.run_button.isEnabled())
                    self.assertTrue(window.stop_button.isEnabled())
                    window.request_run()
                window.results = [absent]
                window.error_type = "PermissionError"
                window.request_run()
                run.assert_not_called()

    def test_other_intent_run_even_before_process(self):
        for name, other in PAIRS:
            with self.window_for(name) as (window, run):
                window.results = [(other, "ABSENT", None, None)]
                window.session.intents[other] = Intent.RUN
                window.update_view()
                self.assertFalse(window.run_button.isEnabled())
                window.request_run()
                run.assert_not_called()


class BrokerGateTests(unittest.TestCase):
    def test_other_appears_inside_final_launch_gate(self):
        for name, other in PAIRS:
            with self.subTest(name=name), session(name, lge=False) as data:
                model, permission, fence, step = data
                step(0)
                dispatch = permission.dispatch

                def changed(lease, action, io=model, peer=other, call=dispatch):
                    io.inventory.items.append(ProcessIdentity(501, io.paths[peer], 2))
                    return call(lease, action)

                with patch.object(permission, "dispatch", changed):
                    step(1)
                self.assertEqual((model.launches, model.submissions), (0, 0))
                self.assertFalse(fence.pending())

    def test_recovery_blocked_by_other_process(self):
        for name, other in PAIRS:
            with self.subTest(name=name), session(name, lge=False) as data:
                model, _, fence, step = data
                step(0)
                step(1)
                self.assertTrue(step(2).submitted)
                model.observation = Observation.CONNECTED
                self.assertEqual(step(3).auth, AuthState.READY)
                model.lose()
                model.inventory.items.append(
                    ProcessIdentity(502, model.paths[other], 2)
                )
                for now in (10, 11, 20):
                    step(now)
                self.assertEqual((model.launches, model.submissions), (1, 1))
                self.assertFalse(fence.pending())

    def test_shared_slot_and_release(self):
        kernel = Mock()
        kernel.CreateMutexW.side_effect = [101, 102, 103]
        factory = Mock(side_effect=lambda *_: nullcontext("tick"))
        guarded = paper.exclusive_factory(factory)
        with (
            patch.object(ctypes, "WinDLL", create=True, return_value=kernel),
            patch.object(ctypes, "set_last_error", create=True),
            patch.object(
                ctypes, "get_last_error", create=True, side_effect=[0, 183, 0]
            ),
        ):
            with guarded(TWS, {}, Mock(), Mock(), object()):
                with self.assertRaisesRegex(RuntimeError, "BROKER_SLOT_UNAVAILABLE"):
                    with guarded(GATEWAY, {}, Mock(), Mock(), object()):
                        self.fail("SECOND_RUN")
                factory.assert_called_once()
                kernel.CloseHandle.assert_called_once_with(102)
            with guarded(GATEWAY, {}, Mock(), Mock(), object()):
                self.assertEqual(factory.call_count, 2)
        calls = kernel.CreateMutexW.call_args_list
        self.assertEqual(len({entry.args[2] for entry in calls}), 1)
        self.assertEqual(kernel.CloseHandle.call_count, 3)

    def test_access_denied_fails_closed(self):
        kernel = Mock()
        kernel.CreateMutexW.return_value = None
        with (
            patch.object(ctypes, "WinDLL", create=True, return_value=kernel),
            patch.object(ctypes, "set_last_error", create=True),
            patch.object(ctypes, "get_last_error", create=True, return_value=5),
            self.assertRaisesRegex(RuntimeError, "BROKER_SLOT_UNAVAILABLE"),
            paper.broker_slot(),
        ):
            self.fail("ACCESS_DENIED")
        kernel.CloseHandle.assert_not_called()

    @unittest.skipUnless(os.name == "nt", "Windows required")
    def test_windows_named_slot(self):
        name = "Global\\LGE_Guardian_Test_" + uuid4().hex
        with paper.broker_slot(name):
            with self.assertRaisesRegex(RuntimeError, "BROKER_SLOT_UNAVAILABLE"):
                with paper.broker_slot(name):
                    self.fail("DUPLICATE")
        with paper.broker_slot(name):
            pass


if __name__ == "__main__":
    unittest.main()
