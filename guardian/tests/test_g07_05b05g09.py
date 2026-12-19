"""G07-05B-05G-09: ізольована перевірка без Windows або Broker API."""

import io
import subprocess
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from guardian import tws_ready_diagnostic as diagnostic
from guardian.auth_fence import AuthFence
from guardian.tests.test_g06_30b10 import FakeJAB, node

COMMAND = ["python", "-m", "guardian.tws_ready_diagnostic"]


class WorkerDiagnosticTests(unittest.TestCase):
    @staticmethod
    def args():
        return Namespace(
            confirm_paper_observe=True,
            pid=42,
            tws=r"C:\Jts\tws.exe",
            owner_pid=12,
            owner_created=11,
            created=22,
            test_coexistence=[
                r"C:\Jts\ibgateway.exe",
                r"D:\LGE\LGE.exe",
                "0",
                "0",
                "0",
                "0",
            ],
        )

    def test_worker_reuses_real_observation_path(self):
        api = FakeJAB()
        output = io.StringIO()
        errors = io.StringIO()
        with (
            patch.object(
                diagnostic.tws,
                "worker",
                side_effect=lambda _: diagnostic.tws.observe_window(api, api.verify),
            ) as call,
            redirect_stderr(errors),
            redirect_stdout(output),
        ):
            args = self.args()
            diagnostic.worker(args)
            call.assert_called_once_with(args)
        self.assertEqual(output.getvalue().strip(), "CONNECTED")
        self.assertEqual(api.clicks, ["DATA", "Close"])
        self.assertEqual(api.outstanding, 0)
        self.assertEqual(
            errors.getvalue().splitlines(),
            [
                "DATA_CLICK_ATTEMPTED",
                "CLOSE_CLICK_ATTEMPTED",
            ],
        )

    def test_worker_requires_isolated_zero_stamp_and_confirmation(self):
        for field, value in (
            ("confirm_paper_observe", False),
            ("test_coexistence", None),
            ("test_coexistence", ["", "", "1", "2", "3", "4"]),
            ("owner_pid", None),
            ("created", None),
        ):
            with (
                self.subTest(field=field),
                patch.object(
                    diagnostic.tws,
                    "worker",
                ) as call,
            ):
                args = self.args()
                setattr(args, field, value)
                with self.assertRaisesRegex(RuntimeError, "WORKER_SCOPE_INVALID"):
                    diagnostic.worker(args)
                call.assert_not_called()

    def test_dialog_status_failure_keeps_exact_reason(self):
        api = FakeJAB("unknown")
        output = io.StringIO()
        errors = io.StringIO()
        with (
            patch.object(
                diagnostic.tws,
                "worker",
                side_effect=lambda _: diagnostic.tws.observe_window(api, api.verify),
            ),
            redirect_stderr(errors),
            redirect_stdout(output),
        ):
            try:
                diagnostic.worker(self.args())
            except RuntimeError as exc:
                diagnostic.report_error(exc)
            else:
                self.fail("Expected probe failure")
        self.assertIn("SITE=tws_ready_probe", output.getvalue())
        self.assertIn("TWS_READY_CODE; PRIMARY_STATUS_AMBIGUOUS", output.getvalue())
        self.assertEqual(api.clicks, ["DATA"])
        self.assertEqual(api.outstanding, 0)
        self.assertEqual(errors.getvalue().splitlines(), ["DATA_CLICK_ATTEMPTED"])

    def test_duplicate_close_is_distinguished(self):
        api = FakeJAB()
        api.dialog.children += (node("push button", "Close", action=True),)
        api.dialog.childrenCount += 1
        with self.assertRaisesRegex(RuntimeError, "BUTTON_AMBIGUOUS"):
            diagnostic.tws.observe_window(api, api.verify)
        self.assertEqual(api.clicks, ["DATA"])


class RunnerTests(unittest.TestCase):
    @staticmethod
    def execute(code, stdout, stderr):
        output = io.StringIO()
        with (
            patch.object(
                diagnostic.subprocess,
                "run",
                return_value=subprocess.CompletedProcess(COMMAND, code, stdout, stderr),
            ) as runner,
            redirect_stdout(output),
        ):
            result = diagnostic.run_probe(COMMAND)
            runner.assert_called_once_with(
                COMMAND,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=60,
                check=False,
            )
        return result, output.getvalue()

    def test_connected_requires_both_actions_exactly_once(self):
        for status, events, passed in (
            (b"CONNECTED", b"DATA_CLICK_ATTEMPTED\nCLOSE_CLICK_ATTEMPTED", True),
            (b"DISCONNECTED", b"DATA_CLICK_ATTEMPTED\nCLOSE_CLICK_ATTEMPTED", False),
            (b"CONNECTED", b"DATA_CLICK_ATTEMPTED", False),
            (
                b"CONNECTED",
                b"DATA_CLICK_ATTEMPTED\nDATA_CLICK_ATTEMPTED\n"
                b"CLOSE_CLICK_ATTEMPTED",
                False,
            ),
            (b"LOGIN", b"", False),
            (b"UNKNOWN", b"", False),
        ):
            with self.subTest(status=status, events=events):
                result, log = self.execute(0, status, events)
                self.assertEqual(result, passed)
                self.assertIn("TWS_READY_RESULT; OBSERVATION=", log)

    def test_failure_reports_fixed_code_and_actions_only(self):
        result, log = self.execute(
            2,
            b"PRIVATE_UI\nJAB_WORKER_DIAG; TYPE=RuntimeError; CODE=OTHER; "
            b"SITE=tws_ready_probe; LINE=23\n"
            b"TWS_READY_CODE; PRIMARY_STATUS_AMBIGUOUS",
            b"PRIVATE_UI\nDATA_CLICK_ATTEMPTED",
        )
        self.assertFalse(result)
        self.assertIn("TWS_READY_CODE=PRIMARY_STATUS_AMBIGUOUS", log)
        self.assertIn("DATA_CLICK_ATTEMPTS=1; CLOSE_CLICK_ATTEMPTS=0", log)
        self.assertNotIn("PRIVATE_UI", log)

    def test_untrusted_failure_not_forwarded(self):
        result, log = self.execute(
            2,
            b"PRIVATE_UI\nJAB_WORKER_DIAG; TYPE=RuntimeError; CODE=PRIVATE_UI; "
            b"SITE=tws_ready_probe; LINE=23\nTWS_READY_CODE; PRIVATE_UI",
            b"PRIVATE_UI",
        )
        self.assertFalse(result)
        self.assertIn("STATUS=NO_STRUCTURED_DIAG", log)
        self.assertIn("TWS_READY_CODE=OTHER", log)
        self.assertNotIn("PRIVATE_UI", log)

    def test_timeout_no_retry(self):
        output = io.StringIO()
        with (
            patch.object(
                diagnostic.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(
                    COMMAND,
                    60,
                    stderr=b"DATA_CLICK_ATTEMPTED\nPRIVATE_UI",
                ),
            ) as runner,
            redirect_stdout(output),
        ):
            self.assertFalse(diagnostic.run_probe(COMMAND))
        self.assertEqual(runner.call_count, 1)
        self.assertIn("CODE=JAB_WORKER_TIMEOUT; NO_RETRY", output.getvalue())
        self.assertNotIn("PRIVATE_UI", output.getvalue())


class ParentTests(unittest.TestCase):
    def test_clear_fence_unchanged_after_both_results(self):
        for result in (False, True):
            with self.subTest(result=result), tempfile.TemporaryDirectory() as tmp:
                fence = AuthFence(Path(tmp))
                fence.provision()
                original = fence.path.read_bytes()
                args = Namespace(confirm_paper_observe=True, pid=42, config=None)
                paths = {
                    "TWS": r"C:\Jts\tws.exe",
                    "IB_GATEWAY": r"C:\Jts\ibgateway.exe",
                    "LGE": r"D:\LGE\LGE.exe",
                }
                backend = Mock(session_id=1)
                backend.session_provider.return_value = 1
                guard = Mock(
                    target=Namespace(pid=42, created=22),
                    owner_pid=12,
                    owner=Namespace(created=11),
                )
                with (
                    patch.object(diagnostic, "os", Namespace(name="nt")),
                    patch.object(
                        diagnostic, "resolve_profiles", return_value=(paths, None)
                    ),
                    patch.object(diagnostic, "fence_path", return_value=fence.path),
                    patch.object(diagnostic, "WindowsBackend", return_value=backend),
                    patch.object(diagnostic, "WindowsIdentityAPI"),
                    patch.object(diagnostic, "IdentityGuard", return_value=guard),
                    patch.object(diagnostic.native, "verify_target") as verify,
                    patch.object(diagnostic, "run_probe", return_value=result) as probe,
                    redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(diagnostic.run(args), result)
                self.assertEqual(verify.call_count, 2)
                probe.assert_called_once()
                command = probe.call_args.args[0]
                self.assertEqual(
                    command[-7:],
                    [
                        diagnostic.FLAG,
                        paths["IB_GATEWAY"],
                        paths["LGE"],
                        "0",
                        "0",
                        "0",
                        "0",
                    ],
                )
                self.assertEqual(fence.path.read_bytes(), original)
                with fence:
                    self.assertFalse(fence.pending())

    def test_fence_pending_blocks_before_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence = AuthFence(Path(tmp))
            fence.provision()
            with fence:
                fence.arm()
            args = Namespace(confirm_paper_observe=True, pid=42, config=None)
            paths = {
                "TWS": r"C:\Jts\tws.exe",
                "IB_GATEWAY": r"C:\Jts\ibgateway.exe",
                "LGE": r"D:\LGE\LGE.exe",
            }
            with (
                patch.object(diagnostic, "os", Namespace(name="nt")),
                patch.object(
                    diagnostic, "resolve_profiles", return_value=(paths, None)
                ),
                patch.object(diagnostic, "fence_path", return_value=fence.path),
                patch.object(diagnostic, "WindowsBackend") as backend,
                patch.object(diagnostic, "run_probe") as probe,
            ):
                with self.assertRaisesRegex(RuntimeError, "FENCE_PENDING"):
                    diagnostic.run(args)
                backend.assert_not_called()
                probe.assert_not_called()
            with fence:
                self.assertTrue(fence.pending())


if __name__ == "__main__":
    unittest.main()
