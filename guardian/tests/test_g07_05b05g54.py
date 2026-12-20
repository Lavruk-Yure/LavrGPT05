"""G07-05B-05G-54 TEST_ONLY: повтор доказу виходу після помилки inventory."""

import unittest
from unittest.mock import patch

from guardian.auth_state_machine import AuthState
from guardian.guardian_core import State
from guardian.process_monitor import ProcessIdentity
from guardian.tests.test_g07_05b05g19 import session


def access_error(number):
    error = PermissionError("private-fixture-text")
    # У Windows winerror має власний дескриптор поза словником винятку.
    setattr(error, "winerror", number)
    if getattr(error, "winerror", None) != number:
        raise AssertionError("FIXTURE_WINERROR_MISMATCH")
    return error


class ExitProofTests(unittest.TestCase):
    def check_case(self, mode, *, fails_at=1):
        success = mode == "transient"
        with session(fault="live_failure") as data:
            model, persisted, step, _, output = data
            if mode == "lge":
                model.add_lge()
            self.assertEqual(step(0).process, State.MISSING_GRACE)
            self.assertEqual(step(3).process, State.STARTING)
            self.assertTrue(step(4).submitted)
            self.assertEqual(step(5).auth, AuthState.READY)
            self.assertEqual(step(6).auth, AuthState.PAPER_UI_LAST_READY)
            child, target = model.child, model.target
            if child is None or target is None:
                self.fail("TARGET_REQUIRED")
            inventory = model.inventory.inventory
            read = model.read
            scans = 0

            def wait_child(timeout):
                self.assertEqual(timeout, 1.0)
                if mode == "wait":
                    raise access_error(31)
                model.lose()
                return 0

            def identity(pid):
                if child.dead and mode == "owner":
                    raise access_error(31)
                return read(pid)

            def snapshot(names):
                nonlocal scans
                if child.dead:
                    scans += 1
                    if scans == fails_at or mode == "persistent":
                        if mode == "replacement":
                            model.inventory.items.append(
                                ProcessIdentity(
                                    target.pid,
                                    target.executable,
                                    target.session_id,
                                )
                            )
                        if mode == "lge":
                            model.reuse_pid()
                        raise access_error(5 if mode == "denied" else 31)
                return inventory(names)

            with (
                patch.object(child, "wait", create=True, side_effect=wait_child),
                patch.object(model.inventory, "inventory", snapshot),
                patch.object(model, "read", identity),
            ):
                result = step(20)
            self.assertEqual((model.launches, model.submissions), (1, 1))
            if success:
                self.assertEqual(result.auth, AuthState.STARTING)
                self.assertEqual(scans, fails_at + 6)
                self.assertEqual(step(21).process, State.MISSING_GRACE)
                self.assertEqual(step(24).process, State.STARTING)
                self.assertTrue(step(25).submitted)
                self.assertEqual(step(26).auth, AuthState.READY)
                self.assertEqual(step(27).auth, AuthState.PAPER_UI_LAST_READY)
                self.assertEqual((model.launches, model.submissions), (2, 2))
            else:
                self.assertEqual(result.auth, AuthState.OPERATOR_REQUIRED)
                self.assertEqual(step(40).auth, AuthState.OPERATOR_REQUIRED)
                self.assertEqual((model.launches, model.submissions), (1, 1))
        self.assertFalse(persisted["pending"])
        log = output.getvalue()
        self.assertNotIn("private-fixture-text", log)
        self.assertEqual("READY_EXIT_CONFIRMED;" in log, success)
        self.assertEqual("READY_EXIT_DIAG;" in log, not success)
        repeat = mode in ("transient", "persistent", "replacement", "lge")
        self.assertEqual(log.count("READY_EXIT_RECHECK;"), int(repeat))
        return log

    def test_second_loss_in_same_run(self):
        with session() as data:
            model, persisted, step, _, output = data
            for now in (0, 3, 4, 5, 6):
                step(now)
            model.lose()
            for now in (20, 23, 24, 25):
                step(now)
            self.assertEqual(step(26).auth, AuthState.PAPER_UI_LAST_READY)
            child = model.child
            if child is None:
                self.fail("TARGET_REQUIRED")
            inventory = model.inventory.inventory
            failed = False

            def snapshot(names):
                nonlocal failed
                if child.dead and not failed:
                    failed = True
                    raise access_error(31)
                return inventory(names)

            def wait_child(timeout):
                self.assertEqual(timeout, 1.0)
                model.lose()
                return 0

            with (
                patch.object(
                    model,
                    "observe",
                    side_effect=RuntimeError(
                        "JAB_WORKER_FAILED",
                    ),
                ),
                patch.object(child, "wait", create=True, side_effect=wait_child),
                patch.object(model.inventory, "inventory", snapshot),
            ):
                self.assertEqual(step(45).auth, AuthState.STARTING)
            self.assertEqual((model.launches, model.submissions), (2, 2))
            self.assertEqual(step(46).process, State.MISSING_GRACE)
            self.assertEqual(step(49).process, State.BACKOFF)
            self.assertEqual(step(90).process, State.STARTING)
            self.assertTrue(step(91).submitted)
            self.assertEqual(step(92).auth, AuthState.READY)
            self.assertEqual(step(27).auth, AuthState.PAPER_UI_LAST_READY)
            self.assertEqual((model.launches, model.submissions), (3, 3))
        self.assertFalse(persisted["pending"])
        self.assertEqual(output.getvalue().count("READY_EXIT_RECHECK;"), 1)

    def test_first_scan(self):
        self.assertIn("PHASE=CONTEXT_BEFORE", self.check_case("transient"))

    def test_final_scan_repeats_both_checks(self):
        self.assertIn("PHASE=CONTEXT_AFTER", self.check_case("transient", fails_at=6))

    def test_persistent_failure_stops(self):
        self.assertIn("EXIT_PROOF_FAILED", self.check_case("persistent"))

    def test_wait_error_is_not_proof(self):
        self.assertIn("PHASE=CHILD_WAIT", self.check_case("wait"))

    def test_owner_error_does_not_retry(self):
        self.assertIn("EXIT_PROOF_FAILED", self.check_case("owner"))

    def test_access_denied_does_not_retry(self):
        self.assertIn("WINERROR=5", self.check_case("denied"))

    def test_replacement_denied(self):
        self.check_case("replacement")

    def test_changed_lge_denied(self):
        self.check_case("lge")


if __name__ == "__main__":
    unittest.main()
