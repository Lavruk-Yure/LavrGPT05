"""G07-05B-05D-14/17 TEST_ONLY: відмова worker не є доказом exit."""

import io
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

from guardian import native_recovery as native
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_core import State
from guardian.process_monitor import ProcessIdentity
from guardian.recovery_cycle import RecoveryCycle
from guardian.recovery_native_session import GATEWAY
from guardian.tests import test_g07_05b03d3 as model_session
from guardian.tests.test_g07_05b03d3 import CoexistenceIO, session

BLOCKED = b"G05-20B2A BLOCKED; NO_ACTIONS; STATE=UNKNOWN"


def worker_failure(pid, fault):
    operation = "OPEN_PROCESS" if fault == "other_api" else "QUERY_IMAGE"
    query_pid = pid + 1 if fault == "wrong_pid" else pid
    winerror = 32 if fault == "other_error" else 5
    site = "windows_backend" if fault == "wrong_site" else "process_identity"
    record = (
        "JAB_WORKER_DIAG; TYPE=OSError; CODE=IDENTITY_QUERY_FAILED; "
        f"SITE={site}; LINE=48; API={operation}; "
        f"QUERY_PID={query_pid}; WINERROR={winerror}"
    ).encode("ascii")
    output = record + b"\n" + BLOCKED + b"\n"
    if fault == "extra_output":
        output += b"unexpected\n"
    code = 3 if fault == "wrong_returncode" else 2
    return code, output


def check_case(case, fault, *, waits, recovers=False, reply_factory=worker_failure):
    original_observe = CoexistenceIO.observe
    output = io.StringIO()

    def observe(observer_model, command):
        if observer_model.now == 10:
            observed_target = observer_model.target
            if observed_target is None:
                raise AssertionError("TARGET_REQUIRED")
            observer_model.check_context(command, "observe")
            code, stdout = reply_factory(observed_target.pid, fault)
            finished = subprocess.CompletedProcess(command, code, stdout)
            with patch.object(native.subprocess, "run", return_value=finished):
                return native.run_worker(command)
        return original_observe(observer_model, command)

    def test_cycle(core, adapter, store, **kwargs):
        # Та сама явно дозволена точка інтеграції, що у Paper GUI.
        return RecoveryCycle(
            core,
            adapter,
            store,
            test_ready_exit=adapter.confirm_ready_exit,
            **kwargs,
        )

    with (
        patch.object(model_session, "RecoveryCycle", side_effect=test_cycle),
        patch.object(CoexistenceIO, "observe", observe),
        redirect_stdout(output),
        session(GATEWAY, lge=True) as data,
    ):
        model, _permission, fence, step = data
        case.assertEqual(step(0).process, State.MISSING_GRACE)
        case.assertEqual(step(1).process, State.STARTING)
        case.assertTrue(step(2).submitted)
        model.observation = Observation.CONNECTED
        case.assertEqual(step(3).auth, AuthState.READY)
        case.assertFalse(fence.pending())
        original_lge = dict(model.lge_identities)
        child = model.child
        if child is None:
            case.fail("CHILD_REQUIRED")

        def wait_child(timeout):
            case.assertEqual(timeout, 1.0)
            if fault in (
                "live_child",
                "wrong_pid",
                "other_api",
                "other_error",
                "wrong_site",
                "wrong_returncode",
                "extra_output",
            ):
                raise subprocess.TimeoutExpired("fixture", timeout)
            target = model.target
            if target is None:
                raise AssertionError("TARGET_REQUIRED")
            if fault == "unconfirmed_exit":
                return 0
            model.lose()
            if fault == "lge_changed":
                model.reuse_pid()
            if fault == "replacement":
                model.inventory.items.append(
                    ProcessIdentity(
                        target.pid,
                        target.executable,
                        target.session_id,
                    )
                )
            return 0

        with patch.object(
            child, "wait", create=True, side_effect=wait_child
        ) as waiting:
            result = step(10)
        case.assertEqual(waiting.call_count, int(waits))
        case.assertEqual((model.launches, model.submissions), (1, 1))
        case.assertFalse(fence.pending())
        if recovers:
            case.assertEqual(result.auth, AuthState.STARTING)
            case.assertEqual(step(11).process, State.MISSING_GRACE)
            case.assertEqual(step(12).process, State.STARTING)
            case.assertTrue(step(13).submitted)
            model.observation = Observation.CONNECTED
            case.assertEqual(step(14).auth, AuthState.READY)
            case.assertFalse(fence.pending())
            case.assertEqual((model.launches, model.submissions), (2, 2))
            case.assertEqual(model.lge_identities, original_lge)
        else:
            case.assertEqual(result.auth, AuthState.OPERATOR_REQUIRED)
            case.assertEqual(step(20).auth, AuthState.OPERATOR_REQUIRED)
            case.assertEqual((model.launches, model.submissions), (1, 1))
        case.assertTrue(all(not any(frame) for frame in model.frames))

    log = output.getvalue()
    case.assertEqual("READY_EXIT_WAIT;" in log, waits)
    case.assertEqual("READY_EXIT_CONFIRMED;" in log, recovers)
    if waits:
        case.assertIn("SOURCE=JAB_WORKER_FAILED", log)
    if recovers:
        case.assertIn("NO_ACTION_THIS_TICK", log)
    return log


class GatewayWorkerExitWaitTests(unittest.TestCase):
    def test_matching_worker_waits_and_restarts_after_exit_proof(self):
        check_case(self, "late_exit", waits=True, recovers=True)

    def test_live_child_remains_blocked(self):
        log = check_case(self, "live_child", waits=True)
        self.assertIn("REASON=CHILD_STILL_RUNNING", log)

    def test_wait_result_not_exit_proof(self):
        log = check_case(self, "unconfirmed_exit", waits=True)
        self.assertIn("REASON=CHILD_EXIT_UNCONFIRMED", log)

    def test_untrusted_diagnostics_do_not_prove_exit(self):
        for fault in (
            "wrong_pid",
            "other_api",
            "other_error",
            "wrong_site",
            "wrong_returncode",
            "extra_output",
        ):
            with self.subTest(fault=fault):
                log = check_case(self, fault, waits=True)
                self.assertIn("REASON=CHILD_STILL_RUNNING", log)

    def test_changed_inventory_after_wait_remains_blocked(self):
        for fault in ("lge_changed", "replacement"):
            with self.subTest(fault=fault):
                log = check_case(self, fault, waits=True)
                self.assertIn("REASON=EXIT_PROOF_FAILED", log)


if __name__ == "__main__":
    unittest.main()
