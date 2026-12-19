"""G07-05B-05G-06 TEST_ONLY: діагностика без зміни рішень TWS."""

import ctypes as c
import io
import os
import tempfile
import unittest
from contextlib import nullcontext, redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian import paper_gui_acceptance as acceptance
from guardian import tws_active_recovery as active
from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_core import State
from guardian.guardian_credentials import CredentialStore
from guardian.recovery_native_session import GATEWAY, TWS
from guardian.recovery_permission import RecoveryPermission
from guardian.tests.test_g06_31e3b import LoginJAB
from guardian.tests.test_g07_05b03d3 import CoexistenceIO
from guardian.tests.test_g07_05b05a import setup_paths
from guardian.tws_auth_diagnostics import Stage, WorkerDiagnostic, result_fields


class DiagnosticTests(unittest.TestCase):
    def test_fixed_stage_and_reason_roundtrip(self):
        record = WorkerDiagnostic()
        for stage in Stage:
            with self.subTest(stage=stage):
                record.mark(stage)
                result = record.failure(RuntimeError("CHILD_UNAVAILABLE"))
                self.assertNotEqual(result, 0)
                fields = result_fields(result)
                self.assertIn(f"STAGE={stage.name}; CODE=CHILD_UNAVAILABLE;", fields)
        record.mark(Stage.POST_SUBMIT_WINDOWS)
        fields = result_fields(
            record.failure(
                RuntimeError("OPERATOR_REQUIRED_WINDOW_CHANGE"),
            )
        )
        self.assertIn("STAGE=POST_SUBMIT_WINDOWS;", fields)
        self.assertIn("CODE=OPERATOR_REQUIRED_WINDOW_CHANGE;", fields)

    def test_unknown_exception_and_exit_redacted(self):
        record = WorkerDiagnostic()
        for exception in (
            RuntimeError("PRIVATE_UI"),
            OSError(5, "PRIVATE_PATH"),
            ValueError("PRIVATE_VALUE"),
        ):
            with self.subTest(error_type=type(exception)):
                fields = result_fields(record.failure(exception))
                self.assertNotIn("PRIVATE_", fields)
                self.assertIn("CODE=OTHER_", fields)
        self.assertIn(
            "CODE=JOB_QUERY_FAILED;",
            result_fields(
                record.failure(OSError(5, "JOB_QUERY_FAILED")),
            ),
        )
        self.assertIn("CODE=UNCLASSIFIED_EXIT;", result_fields(2))
        self.assertIn("CODE=INVALID_RESULT;", result_fields("PRIVATE_VALUE"))
        self.assertIn("CODE=INVALID_RESULT;", result_fields(True))
        self.assertEqual(
            result_fields(0),
            "STAGE=COMPLETE; CODE=SUCCESS; RETURN_CODE=0",
        )

    def test_worker_status_legacy_and_success_preserved(self):
        legacy = SimpleNamespace(test_coexistence=None)
        diagnostic_args = SimpleNamespace(test_coexistence=["fixture"])
        with patch.object(active, "worker", side_effect=RuntimeError("PRIVATE_UI")):
            self.assertEqual(active.worker_status(legacy), 2)

        def blocked(_args, *, diagnostic):
            diagnostic.mark(Stage.POST_SUBMIT_SCAN)
            raise RuntimeError("CONTEXT_INFO_FAILED")

        with patch.object(active, "worker", side_effect=blocked):
            result = active.worker_status(diagnostic_args)
            self.assertIn(
                "STAGE=POST_SUBMIT_SCAN; CODE=CONTEXT_INFO_FAILED;",
                result_fields(result),
            )
        with patch.object(active, "worker", return_value=0):
            self.assertEqual(active.worker_status(diagnostic_args), 0)
            self.assertEqual(active.worker_status(legacy), 0)

    def test_form_diagnostic_preserves_one_click_and_wipe(self):
        for click_ok in (True, False):
            with self.subTest(click_ok=click_ok), CredentialStore() as store:
                bridge = LoginJAB(click_ok=click_ok)
                fence = Mock()
                fence.pending.return_value = True
                record = WorkerDiagnostic()
                store.put(TWS, bytearray(b"fixture-user"), bytearray(b"fixture-pass"))
                if click_ok:
                    active.submit_form(
                        bridge,
                        1,
                        bridge.verify,
                        fence,
                        store,
                        diagnostic=record,
                    )
                else:
                    with self.assertRaisesRegex(
                        RuntimeError,
                        "PROTECTED_SUBMIT_BLOCKED",
                    ):
                        active.submit_form(
                            bridge,
                            1,
                            bridge.verify,
                            fence,
                            store,
                            diagnostic=record,
                        )
                self.assertEqual(record.stage, Stage.CLICK_ATTEMPTED)
                fence.claim_submission.assert_called_once()
                self.assertEqual(bridge.clicks, ["Paper Log In"])
                self.assertEqual(bridge.outstanding, 0)
                self.assertFalse(store.has_credentials(TWS))


class NativeWorkerPhaseTests(unittest.TestCase):
    @staticmethod
    def check_phase(fault):
        args = SimpleNamespace(
            owner=123,
            worker=456,
            tws="tws.exe",
            gateway="ibgateway.exe",
            lge="LGE.exe",
            pid=777,
            owner_created=1,
            created=2,
            test_coexistence=["fixture"],
        )
        owner = SimpleNamespace(sid=b"sid", session_id=1, created=1)
        target = SimpleNamespace(created=2)
        guard = Mock(owner=owner, target=target)
        identity_api = Mock()
        identity_api.read.return_value = owner
        submitted = False

        def in_job(_process, _job, member):
            c.cast(member, c.POINTER(active.BOOL)).contents.value = 1
            return True

        def submit(*_args, **_kwargs):
            nonlocal submitted
            submitted = True

        def windows(_pid):
            return (1, 2) if submitted and fault == "windows" else (1,)

        def scan_window(*_args):
            if fault == "scan":
                raise RuntimeError("CHILD_UNAVAILABLE")
            return nullcontext(
                (
                    1,
                    (3,),
                    frozenset(
                        {
                            "simulated trading",
                            "mosaic",
                            "new window",
                        }
                    ),
                    (),
                )
            )

        with (
            patch.dict("sys.modules", {"msvcrt": Mock()}),
            patch.object(active.os, "getppid", return_value=123),
            patch.object(active, "WindowsIdentityAPI", return_value=identity_api),
            patch.object(active, "WindowsBackend"),
            patch.object(active, "IdentityGuard", return_value=guard),
            patch.object(active, "JobAPI", return_value=Mock(in_job=in_job)),
            patch.object(active, "PendingReader"),
            patch.object(active, "worker_context", return_value=None),
            patch.object(active, "verify_target", return_value=target),
            patch.object(active, "target_windows", side_effect=windows),
            patch.object(active, "PaperJAB"),
            patch.object(active.os, "set_handle_inheritable", create=True),
            patch.object(active.os, "O_BINARY", 0, create=True),
            patch.object(active.os, "fdopen", return_value=nullcontext(io.BytesIO())),
            patch.object(active, "receive_frame"),
            patch.object(active, "submit_form", side_effect=submit) as action,
            patch.object(active, "scan", side_effect=scan_window),
        ):
            result = active.worker_status(args)
            action.assert_called_once()
        return result_fields(result)

    def test_windows_failure_reports_post_submit_stage(self):
        self.assertIn(
            "STAGE=POST_SUBMIT_WINDOWS; CODE=OPERATOR_REQUIRED_WINDOW_CHANGE;",
            self.check_phase("windows"),
        )

    def test_scan_failure_reports_post_submit_stage(self):
        self.assertIn(
            "STAGE=POST_SUBMIT_SCAN; CODE=CHILD_UNAVAILABLE;", self.check_phase("scan")
        )

    def test_authenticated_ui_result_stays_zero(self):
        self.assertIn("CODE=SUCCESS; RETURN_CODE=0", self.check_phase("success"))


class ParentSessionTests(unittest.TestCase):
    def check_session(self, profile, fault):
        output = io.StringIO()
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {"LOCALAPPDATA": tmp},
            ),
        ):
            paths = setup_paths(Path(tmp))
            directory = acceptance.fence_directory(profile)
            directory.mkdir(parents=True)
            AuthFence(directory).provision()
            model = CoexistenceIO(profile, paths)
            permission = RecoveryPermission()
            lease = permission.enable()
            factory = acceptance.make_factory(profile)
            if lease is None:
                raise AssertionError("LEASE_REQUIRED")

            def exchange(frame, command, deadline):
                result = model.exchange(frame, command, deadline)
                model.observation = Observation.CONNECTED
                if fault == "timeout":
                    raise RuntimeError("AUTH_WORKER_TIMEOUT")
                if fault == "unknown":
                    raise RuntimeError("PRIVATE_UI")
                if fault == "worker":
                    record = WorkerDiagnostic()
                    record.mark(Stage.POST_SUBMIT_WINDOWS)
                    return record.failure(
                        RuntimeError("OPERATOR_REQUIRED_WINDOW_CHANGE"),
                    )
                return result

            with (
                patch.object(acceptance, "WindowsAPI", return_value=model.inventory),
                patch.object(acceptance, "WindowsIdentityAPI", return_value=model),
                patch.object(acceptance, "current_session_id", return_value=2),
                patch.object(acceptance.subprocess, "Popen", side_effect=model.launch),
                patch.object(acceptance.gateway_auth, "exchange_active", exchange),
                patch.object(acceptance, "run_worker", model.observe),
                patch.object(acceptance, "gateway_login_ready", model.login_ready),
                patch.object(acceptance, "is_login_window", model.login_ready),
                patch.object(acceptance, "monotonic", lambda: model.now),
                redirect_stdout(output),
                CredentialStore() as store,
            ):
                store.put(
                    profile,
                    bytearray(b"fixture-user"),
                    bytearray(b"fixture-pass"),
                )
                with factory(profile, paths, store, permission, lease) as tick:
                    self.assertEqual(tick().process, State.MISSING_GRACE)
                    model.now = 3
                    self.assertEqual(tick().process, State.STARTING)
                    model.now = 4
                    if fault is None:
                        self.assertTrue(tick().submitted)
                        model.now = 5
                        self.assertEqual(tick().auth, AuthState.READY)
                    else:
                        self.assertEqual(tick().auth, AuthState.OPERATOR_REQUIRED)
                        model.now = 100
                        self.assertEqual(tick().auth, AuthState.OPERATOR_REQUIRED)
                self.assertEqual((model.launches, model.submissions), (1, 1))
                self.assertTrue(all(not any(frame) for frame in model.frames))
            with AuthFence(directory) as reopened:
                self.assertEqual(reopened.pending(), fault is not None)
        log = output.getvalue()
        self.assertNotIn("PRIVATE_UI", log)
        self.assertNotIn("fixture-user", log)
        self.assertNotIn("fixture-pass", log)
        return log

    def test_worker_failure_keeps_fence_and_blocks_retry(self):
        log = self.check_session(TWS, "worker")
        self.assertIn("TWS_AUTH_WORKER_RESULT; PROFILE=TWS;", log)
        self.assertIn(
            "STAGE=POST_SUBMIT_WINDOWS; CODE=OPERATOR_REQUIRED_WINDOW_CHANGE;",
            log,
        )
        self.assertIn("FENCE_PENDING=True; LAUNCHES=1;", log)
        self.assertIn("AUTH_DISPATCHES=1; SUBMITS_REPORTED=0", log)

    def test_exchange_failure_diagnostic_and_pending(self):
        for fault, reason in (
            ("timeout", "AUTH_WORKER_TIMEOUT"),
            ("unknown", "OTHER_RUNTIME_ERROR"),
        ):
            with self.subTest(fault=fault):
                log = self.check_session(TWS, fault)
                self.assertIn(
                    f"TWS_AUTH_EXCHANGE_DIAG; PROFILE=TWS; CODE={reason}", log
                )
                self.assertNotIn("TWS_AUTH_WORKER_RESULT;", log)
                self.assertIn("AUTH_DISPATCHES=1; SUBMITS_REPORTED=0", log)

    def test_success_and_gateway_unchanged(self):
        log = self.check_session(TWS, None)
        self.assertIn("TWS_AUTH_WORKER_RESULT; PROFILE=TWS; STAGE=COMPLETE;", log)
        self.assertIn("FENCE_PENDING=False", log)
        gateway_log = self.check_session(GATEWAY, None)
        self.assertNotIn("TWS_AUTH_", gateway_log)


if __name__ == "__main__":
    unittest.main()
