"""G07-05B-05D-07 TEST_ONLY: діагностика без реальних запусків або broker I/O."""

import io
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from types import SimpleNamespace
from unittest.mock import patch

from guardian import native_recovery as native
from guardian.auth_state_machine import Observation

COMMAND = (
    "python",
    "-m",
    "guardian.native_recovery",
    "--worker",
    "--test-coexistence",
    "tws.exe",
    "LGE.exe",
    "0",
    "0",
    "0",
    "0",
)
KNOWN = (
    b"JAB_WORKER_DIAG; TYPE=RuntimeError; CODE=COEXISTENCE_INVENTORY_INVALID; "
    b"SITE=recovery_coexistence; LINE=62"
)


class NativeDiagnosticTests(unittest.TestCase):
    def run_reply(self, returncode, stdout, command=COMMAND):
        capture = io.StringIO()
        reply = subprocess.CompletedProcess(command, returncode, stdout)
        with (
            patch.object(native.subprocess, "run", return_value=reply),
            redirect_stdout(capture),
        ):
            if returncode:
                with self.assertRaisesRegex(RuntimeError, "^JAB_WORKER_FAILED$"):
                    native.run_worker(command)
            else:
                self.assertEqual(native.run_worker(command), Observation.CONNECTED)
        return capture.getvalue()

    def test_worker_diagnostic_safe_and_failure_preserved(self):
        output = self.run_reply(
            2, KNOWN + b"\nG05-20B2A BLOCKED; NO_ACTIONS; STATE=UNKNOWN\n"
        )
        self.assertIn(KNOWN.decode("ascii"), output)
        self.assertIn("RETURN_CODE=2", output)

    def test_worker_success_and_legacy_unchanged(self):
        output = self.run_reply(0, Observation.CONNECTED.value.encode("ascii"))
        self.assertEqual(output, "")
        self.assertEqual(self.run_reply(2, KNOWN, COMMAND[:4]), "")

    def test_worker_redacts_unknown_malformed_and_duplicate_records(self):
        for reply in (
            b"fixture-password",
            KNOWN.replace(b"COEXISTENCE_INVENTORY_INVALID", b"FIXTURE_PASSWORD"),
            KNOWN.replace(b"recovery_coexistence", b"private_path"),
            KNOWN + b"; PASSWORD=fixture-password",
            KNOWN + b"\n" + KNOWN,
            KNOWN.replace(b"LINE=62", b"LINE=0"),
        ):
            with self.subTest(reply=reply):
                output = self.run_reply(2, reply)
                self.assertEqual(
                    output,
                    "JAB_WORKER_DIAG; STATUS=NO_STRUCTURED_DIAG; RETURN_CODE=2\n",
                )

    def test_parent_fields_fixed_code_and_source_without_path(self):
        try:
            exec(
                compile(
                    'raise RuntimeError("COEXISTENCE_INVENTORY_INVALID")',
                    r"C:\private\recovery_coexistence.py",
                    "exec",
                ),
                {},
            )
        except RuntimeError as exc:
            fields = native.diagnostic_fields(exc)
            self.assertEqual(
                fields,
                "TYPE=RuntimeError; CODE=COEXISTENCE_INVENTORY_INVALID; "
                "SITE=recovery_coexistence; LINE=1",
            )
        else:
            self.fail("RuntimeError expected")
        hidden = native.diagnostic_fields(RuntimeError("fixture-password; C:\\private"))
        self.assertEqual(hidden, "TYPE=RuntimeError; CODE=OTHER; SITE=OTHER; LINE=0")

    def test_ready_probe_diagnoses_but_still_denies_unknown_error(self):
        from guardian.recovery_native_session import PersistentBrokerAdapter

        adapter = object.__new__(PersistentBrokerAdapter)
        adapter.profile = "IB_GATEWAY"
        adapter.backend = SimpleNamespace(test_coexistence=True)
        guard = SimpleNamespace(target=SimpleNamespace(pid=123))
        # Код діагностики не потрапляє до allowlist доказу завершення.
        failure = RuntimeError("COEXISTENCE_INVENTORY_INVALID")
        capture = io.StringIO()
        with redirect_stdout(capture):
            self.assertFalse(adapter.confirm_ready_exit(guard, failure))
        self.assertIn("READY_PROBE_DIAG;", capture.getvalue())
        self.assertIn("CODE=COEXISTENCE_INVENTORY_INVALID", capture.getvalue())
        self.assertIn("REASON=UNCLASSIFIED_ERROR", capture.getvalue())
        self.assertNotIn("READY_EXIT_CONFIRMED", capture.getvalue())

    def test_worker_main_only_test_coexistence(self):
        for context in (True, False):
            with self.subTest(context=context):
                capture = io.StringIO()
                argv = ["native_recovery", *(COMMAND[3:] if context else COMMAND[3:4])]
                with (
                    patch.object(sys, "argv", argv),
                    patch.object(native.os, "name", "nt"),
                    patch.object(
                        native, "worker", side_effect=RuntimeError("fixture-password")
                    ),
                    redirect_stdout(capture),
                ):
                    self.assertEqual(native.main(), 2)
                output = capture.getvalue()
                self.assertNotIn("fixture-password", output)
                self.assertIn("BLOCKED; NO_ACTIONS; STATE=UNKNOWN", output)
                self.assertEqual("JAB_WORKER_DIAG;" in output, context)


if __name__ == "__main__":
    unittest.main()
