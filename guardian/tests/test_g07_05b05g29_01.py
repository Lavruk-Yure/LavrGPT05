"""G07-05B-05G-29-01 TEST_ONLY: зміни групи LGE у quiet TWS."""

import subprocess
import unittest
from dataclasses import replace
from unittest.mock import patch

from guardian import native_recovery as native
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_core import State
from guardian.process_monitor import ProcessIdentity
from guardian.recovery_native_session import GATEWAY
from guardian.tests.test_g07_05b03d3 import CoexistenceIO
from guardian.tests.test_g07_05b05f03 import add_member
from guardian.tests.test_g07_05b05f07 import remove_member
from guardian.tests.test_g07_05b05g19 import session


class QuietLgeTransitionTests(unittest.TestCase):
    def start(self, step):
        self.assertEqual(step(0).process, State.MISSING_GRACE)
        self.assertEqual(step(3).process, State.STARTING)
        self.assertTrue(step(4).submitted)
        self.assertEqual(step(5).auth, AuthState.READY)
        self.assertEqual(step(6).auth, AuthState.PAPER_UI_LAST_READY)

    def unchanged(self, model, target, calls):
        self.assertEqual(model.target, target)
        self.assertEqual((model.launches, model.submissions), (1, 1))
        self.assertTrue(all(not any(frame) for frame in model.frames))
        self.assertTrue(all(quiet for now, quiet, _ in calls if now > 5))

    def test_known_group_shutdown_then_startup_and_repeated_shutdown(self):
        # Після тихого підтвердження зберігається саме нова група LGE.
        for first, last in ((10, 11), (11, 10)):
            with self.subTest(first=first), session() as data:
                model, persisted, step, calls, output = data
                model.add_lge()
                self.start(step)
                target = model.target
                remove_member(model, first)
                self.assertEqual(step(7).auth, AuthState.UNKNOWN)
                self.assertEqual(step(8).auth, AuthState.UNKNOWN)
                remove_member(model, last)
                self.assertEqual(step(9).auth, AuthState.PAPER_UI_LAST_READY)
                add_member(model, 30, 8)
                self.assertEqual(step(10).auth, AuthState.UNKNOWN)
                add_member(model, 31, 30)
                self.assertEqual(step(11).auth, AuthState.PAPER_UI_LAST_READY)
                remove_member(model, 31)
                self.assertEqual(step(12).auth, AuthState.UNKNOWN)
                remove_member(model, 30)
                self.assertEqual(step(13).auth, AuthState.PAPER_UI_LAST_READY)
                self.unchanged(model, target, calls)
                self.assertEqual(
                    [now for now, quiet, _ in calls if quiet],
                    [6, 9, 11, 13],
                )
            self.assertFalse(persisted["pending"])
            log = output.getvalue()
            self.assertEqual(log.count("LGE_SHUTDOWN_CONFIRMED; PROFILE=TWS"), 2)
            self.assertIn("LGE_STARTUP_CONFIRMED; PROFILE=TWS", log)

    def test_native_worker_permission_failure_during_lge_shutdown(self):
        original = CoexistenceIO.observe

        def observe(observer_model, command):
            actual = original(observer_model, command)
            if observer_model.now == 7:
                self.assertIn(native.TWS_QUIET_FLAG, command)
                remove_member(observer_model, 10)
                remove_member(observer_model, 11)
                reply = subprocess.CompletedProcess(
                    command,
                    2,
                    b"JAB_WORKER_DIAG; TYPE=PermissionError; CODE=OTHER; "
                    b"SITE=windows_backend; LINE=138",
                    b"",
                )
                with patch.object(native.subprocess, "run", return_value=reply):
                    return native.run_worker(command)
            return actual

        with patch.object(CoexistenceIO, "observe", observe), session() as data:
            model, persisted, step, calls, output = data
            model.add_lge()
            self.start(step)
            target = model.target
            self.assertEqual(step(7).auth, AuthState.UNKNOWN)
            self.assertEqual(step(8).auth, AuthState.PAPER_UI_LAST_READY)
            self.unchanged(model, target, calls)
            self.assertIn(("observe", ("0", "0", "0", "0")), model.stamps)
        self.assertFalse(persisted["pending"])
        log = output.getvalue()
        self.assertIn("TYPE=PermissionError; CODE=OTHER; SITE=windows_backend", log)
        self.assertIn("DATA_CLICK_ATTEMPTS=0; CLOSE_CLICK_ATTEMPTS=0", log)
        self.assertIn("LGE_SHUTDOWN_WAIT; PROFILE=TWS", log)
        self.assertIn("LGE_SHUTDOWN_CONFIRMED; PROFILE=TWS", log)
        self.assertNotIn("READY_EXIT_WAIT;", log)

    def test_complete_group_refreshes_known_members_without_wait(self):
        with session() as data:
            model, persisted, step, calls, output = data
            self.start(step)
            target = model.target
            model.add_lge()
            self.assertEqual(step(7).auth, AuthState.PAPER_UI_LAST_READY)
            remove_member(model, 11)
            self.assertEqual(step(8).auth, AuthState.UNKNOWN)
            remove_member(model, 10)
            self.assertEqual(step(9).auth, AuthState.PAPER_UI_LAST_READY)
            self.unchanged(model, target, calls)
        self.assertFalse(persisted["pending"])
        self.assertIn("LGE_SHUTDOWN_CONFIRMED; PROFILE=TWS", output.getvalue())

    def test_direct_access_denied_with_proved_group_shrink(self):
        with session() as data:
            model, persisted, step, calls, output = data
            model.add_lge()
            self.start(step)
            target = model.target
            original = model.inventory.inventory
            reads = 0

            def inventory(names):
                nonlocal reads
                reads += 1
                if reads == 2:
                    remove_member(model, 11)
                    exc = PermissionError(13, "fixture access denied")
                    setattr(exc, "winerror", 5)
                    raise exc
                return original(names)

            with patch.object(model.inventory, "inventory", inventory):
                self.assertEqual(step(7).auth, AuthState.UNKNOWN)
            remove_member(model, 10)
            self.assertEqual(step(8).auth, AuthState.PAPER_UI_LAST_READY)
            self.unchanged(model, target, calls)
        self.assertFalse(persisted["pending"])
        self.assertIn("LGE_SHUTDOWN_CONFIRMED; PROFILE=TWS", output.getvalue())

    def test_timeout_and_nonmonotonic_group_remain_blocked(self):
        for fault in ("timeout", "pid_reuse", "foreign_broker", "broker_exit"):
            with self.subTest(fault=fault), session() as data:
                model, persisted, step, calls, output = data
                model.add_lge()
                self.start(step)
                target = model.target
                remove_member(model, 11)
                self.assertEqual(step(7).auth, AuthState.UNKNOWN)
                if fault == "pid_reuse":
                    model.lge_identities[10] = replace(
                        model.lge_identities[10],
                        created=99,
                    )
                elif fault == "foreign_broker":
                    model.inventory.items.append(
                        ProcessIdentity(300, model.paths[GATEWAY], 2),
                    )
                elif fault == "broker_exit":
                    model.lose()
                    target = None
                now = 17 if fault == "timeout" else 8
                self.assertEqual(step(now).auth, AuthState.OPERATOR_REQUIRED)
                self.assertEqual(step(30).auth, AuthState.OPERATOR_REQUIRED)
                self.unchanged(model, target, calls)
            self.assertFalse(persisted["pending"])
            self.assertNotIn("LGE_SHUTDOWN_CONFIRMED;", output.getvalue())

    def test_ui_unconfirmed_after_group_shutdown_stays_blocked(self):
        for fault in ("wrong_result", "unknown"):
            with self.subTest(fault=fault), session(fault=fault) as data:
                model, persisted, step, calls, output = data
                model.add_lge()
                self.start(step)
                target = model.target
                remove_member(model, 11)
                self.assertEqual(step(19).auth, AuthState.UNKNOWN)
                remove_member(model, 10)
                self.assertEqual(step(20).auth, AuthState.OPERATOR_REQUIRED)
                self.assertEqual(step(21).auth, AuthState.OPERATOR_REQUIRED)
                self.unchanged(model, target, calls)
            self.assertFalse(persisted["pending"])
            self.assertIn("LGE_SHUTDOWN_DENIED; PROFILE=TWS", output.getvalue())

    def test_nonquiet_tws_has_no_lge_wait(self):
        with session(quiet_tws=False) as data:
            model, persisted, step, _calls, output = data
            model.add_lge()
            self.assertEqual(step(0).process, State.MISSING_GRACE)
            self.assertEqual(step(3).process, State.STARTING)
            self.assertTrue(step(4).submitted)
            self.assertEqual(step(5).auth, AuthState.READY)
            remove_member(model, 11)
            self.assertEqual(step(6).auth, AuthState.OPERATOR_REQUIRED)
            self.assertEqual((model.launches, model.submissions), (1, 1))
        self.assertFalse(persisted["pending"])
        self.assertNotIn("LGE_SHUTDOWN_WAIT;", output.getvalue())

    def test_recovery_after_lge_transition_has_full_probe_on_new_pid(self):
        with session() as data:
            model, persisted, step, calls, _output = data
            model.add_lge()
            self.start(step)
            remove_member(model, 11)
            self.assertEqual(step(7).auth, AuthState.UNKNOWN)
            remove_member(model, 10)
            self.assertEqual(step(8).auth, AuthState.PAPER_UI_LAST_READY)
            model.lose()
            self.assertEqual(step(20).process, State.MISSING_GRACE)
            self.assertEqual(step(23).process, State.STARTING)
            self.assertTrue(step(24).submitted)
            self.assertEqual(step(25).auth, AuthState.READY)
            self.assertEqual(step(26).auth, AuthState.PAPER_UI_LAST_READY)
            self.assertEqual((model.launches, model.submissions), (2, 2))
            self.assertEqual(
                [
                    now
                    for now, quiet, observed in calls
                    if not quiet and observed == Observation.CONNECTED
                ],
                [5, 25],
            )
        self.assertFalse(persisted["pending"])


if __name__ == "__main__":
    unittest.main()
