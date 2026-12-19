"""G07-05B-05G-18 TEST_ONLY: метадані TWS без відкриття Connections."""

import io
import subprocess
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import Mock, patch

from guardian import tws_ready_diagnostic as diagnostic
from guardian.auth_fence import AuthFence
from guardian.tests.test_g06_30b10 import FakeJAB, node

COMMAND = ["python", "-m", "guardian.tws_ready_diagnostic"]
RECORD = (
    b"TWS_MAIN_METADATA; PAPER_UI=AUTHENTICATED; DATA_NAME=DATA; "
    b"DATA_DESCRIPTION=EMPTY; PRIMARY_ROW=UNVERIFIED"
)


class MetadataTests(unittest.TestCase):
    def check(self, api):
        try:
            return diagnostic.inspect_main(api, api.verify)
        finally:
            self.assertEqual(api.clicks, [])
            self.assertEqual(api.outstanding, 0)

    def test_main_without_status_is_not_verified(self):
        self.assertEqual(self.check(FakeJAB()), RECORD.decode("ascii"))

    def test_primary_row_reported_without_data_click(self):
        api = FakeJAB()
        api.main.children += (
            node(
                "panel",
                "",
                (
                    node("label", "Primary"),
                    node("label", "connected"),
                ),
            ),
        )
        api.main.childrenCount += 1
        self.assertIn("PRIMARY_ROW=CONNECTED", self.check(api))

    def test_metadata_hints_never_return_raw_text(self):
        for raw, expected in (
            ("", "EMPTY"),
            ("DATA", "DATA"),
            ("Market data connectivity status", "CONNECTIVITY_LABEL"),
            ("connected PRIVATE_UI", "CONNECTED_HINT"),
            ("disconnected PRIVATE_UI", "DISCONNECTED_HINT"),
            ("not connected PRIVATE_UI", "AMBIGUOUS_HINT"),
            ("PRIVATE_UI", "OTHER"),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(
                    diagnostic.metadata_hint(raw.encode("utf-16-le")),
                    expected,
                )

    def test_login_and_ambiguous_button_fail_without_actions(self):
        for api, code in (
            (FakeJAB(login=True), "AUTHENTICATED_UI_REQUIRED"),
            (FakeJAB(duplicate=True), "BUTTON_AMBIGUOUS"),
        ):
            with self.subTest(code=code), self.assertRaisesRegex(RuntimeError, code):
                self.check(api)

    def test_existing_dialog_blocks_without_actions(self):
        api = FakeJAB()
        api.windows = frozenset({1, 2})
        with self.assertRaisesRegex(RuntimeError, "INITIAL_WINDOW_COUNT_INVALID"):
            self.check(api)

    def test_worker_uses_metadata_observer_only(self):
        args = Namespace(
            confirm_paper_observe=True,
            main_metadata_only=True,
            pid=42,
            tws=r"C:\Jts\tws.exe",
            owner_pid=12,
            owner_created=11,
            created=22,
            test_coexistence=["gateway", "lge", "0", "0", "0", "0"],
        )
        output = io.StringIO()
        with (
            patch.object(
                diagnostic.tws, "worker", return_value=RECORD.decode("ascii")
            ) as worker,
            redirect_stdout(output),
        ):
            diagnostic.worker(args)
            worker.assert_called_once_with(args, observer=diagnostic.inspect_main)
        self.assertEqual(output.getvalue().strip(), RECORD.decode("ascii"))


class RunnerTests(unittest.TestCase):
    def test_exact_report_is_diagnostic_not_ready(self):
        reply = subprocess.CompletedProcess(COMMAND, 0, RECORD, b"PRIVATE_UI")
        output = io.StringIO()
        with (
            patch.object(diagnostic.subprocess, "run", return_value=reply) as runner,
            redirect_stdout(output),
        ):
            self.assertTrue(diagnostic.run_metadata_probe(COMMAND))
            runner.assert_called_once()
        log = output.getvalue()
        self.assertIn("DATA_CLICK_ATTEMPTS=0; CLOSE_CLICK_ATTEMPTS=0", log)
        self.assertIn("BROKER_READY=UNVERIFIED", log)
        self.assertNotIn("PRIVATE_UI", log)

    def test_unknown_or_click_marker_blocks(self):
        for stdout, stderr in (
            (RECORD + b" PRIVATE_UI", b""),
            (RECORD + b"\n" + RECORD, b""),
            (RECORD, b"DATA_CLICK_ATTEMPTED"),
            (RECORD, b"CLOSE_CLICK_ATTEMPTED"),
        ):
            with (
                self.subTest(stdout=stdout, stderr=stderr),
                patch.object(
                    diagnostic.subprocess,
                    "run",
                    return_value=subprocess.CompletedProcess(
                        COMMAND, 0, stdout, stderr
                    ),
                ),
            ):
                output = io.StringIO()
                with (
                    redirect_stdout(output),
                    self.assertRaisesRegex(RuntimeError, "WORKER_PROTOCOL_INVALID"),
                ):
                    diagnostic.run_metadata_probe(COMMAND)
                self.assertNotIn("PRIVATE_UI", output.getvalue())

    def test_timeout_no_retry(self):
        output = io.StringIO()
        with (
            patch.object(
                diagnostic.subprocess,
                "run",
                side_effect=subprocess.TimeoutExpired(COMMAND, 60),
            ) as runner,
            redirect_stdout(output),
        ):
            self.assertFalse(diagnostic.run_metadata_probe(COMMAND))
            runner.assert_called_once()
        self.assertIn("CODE=JAB_WORKER_TIMEOUT", output.getvalue())


class ParentTests(unittest.TestCase):
    def test_metadata_mode_uses_clear_fence_and_separate_runner(self):
        with tempfile.TemporaryDirectory() as tmp:
            fence = AuthFence(Path(tmp))
            fence.provision()
            original = fence.path.read_bytes()
            args = Namespace(
                confirm_paper_observe=True,
                main_metadata_only=True,
                pid=42,
                config=None,
            )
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
                patch.object(diagnostic, "run_probe") as active_probe,
                patch.object(
                    diagnostic, "run_metadata_probe", return_value=True
                ) as probe,
                redirect_stdout(io.StringIO()),
            ):
                self.assertTrue(diagnostic.run(args))
            active_probe.assert_not_called()
            probe.assert_called_once()
            self.assertEqual(probe.call_args.args[0][-1], diagnostic.METADATA_FLAG)
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(fence.path.read_bytes(), original)
            with fence:
                self.assertFalse(fence.pending())


if __name__ == "__main__":
    unittest.main()
