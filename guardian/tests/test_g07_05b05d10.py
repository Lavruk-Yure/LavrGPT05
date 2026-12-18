"""G07-05B-05D-10 TEST_ONLY: метадані Win32 без нативного I/O."""

import io
import subprocess
import unittest
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

from guardian import native_recovery as native
from guardian import process_identity as identity

PID = 9324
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
DIAG = (
    b"JAB_WORKER_DIAG; TYPE=OSError; CODE=IDENTITY_QUERY_FAILED; "
    b"SITE=process_identity; LINE=47"
)
SUFFIX = b"; API=OPEN_PROCESS; QUERY_PID=9324; WINERROR=5"


class IdentityDiagnosticTests(unittest.TestCase):
    def assert_query_error(self, error, operation, last_error=5):
        self.assertIs(type(error), OSError)
        self.assertEqual(str(error), "IDENTITY_QUERY_FAILED")
        self.assertIsNone(getattr(error, "winerror", None))
        self.assertEqual(
            getattr(error, "_identity_query", None),
            (operation, PID, last_error),
        )
        self.assertIn(
            f"API={operation}; QUERY_PID={PID}; WINERROR={last_error}",
            native.diagnostic_fields(error),
        )

    def test_identity_api_failure_operation_and_pid(self):
        for method, operation in (
            ("open", "OPEN_PROCESS"),
            ("image", "QUERY_IMAGE"),
            ("times", "GET_PROCESS_TIMES"),
            ("open_token", "OPEN_PROCESS_TOKEN"),
        ):
            with self.subTest(operation=operation):
                api = object.__new__(identity.WindowsIdentityAPI)
                api.open = Mock(return_value=1)
                api.wait = Mock(return_value=258)
                api.image = Mock(return_value=1)
                api.times = Mock(return_value=1)
                api.open_token = Mock(return_value=1)
                api.close = Mock()
                setattr(api, method, Mock(return_value=0))
                with (
                    patch.object(
                        identity.c, "get_last_error", return_value=5, create=True
                    ),
                    self.assertRaises(OSError) as caught,
                ):
                    api.read(PID)
                self.assert_query_error(caught.exception, operation)
                if method == "open":
                    api.close.assert_not_called()
                else:
                    api.close.assert_called_once_with(1)

    def test_token_query_operation_and_pid(self):
        for kind, operation in (
            (1, "GET_TOKEN_USER"),
            (12, "GET_TOKEN_SESSION"),
        ):
            with self.subTest(operation=operation):
                api = object.__new__(identity.WindowsIdentityAPI)

                def token_info(_token, _kind, _buf, _size, needed):
                    needed._obj.value = 4
                    return 0

                api.token_info = Mock(side_effect=token_info)
                with (
                    patch.object(
                        identity.c,
                        "get_last_error",
                        side_effect=(122, 5),
                        create=True,
                    ),
                    self.assertRaises(OSError) as caught,
                ):
                    api._token_buffer(1, kind, PID)
                self.assert_query_error(caught.exception, operation)
                self.assertEqual(api.token_info.call_count, 2)

    def test_success_does_not_read_last_error(self):
        with patch.object(identity.c, "get_last_error", create=True) as last:
            self.assertIsNone(identity._require(1, "OPEN_PROCESS", PID))
        last.assert_not_called()

    def run_failed_worker(self, output):
        capture = io.StringIO()
        finished = subprocess.CompletedProcess(COMMAND, 2, output)
        with (
            patch.object(native.subprocess, "run", return_value=finished),
            redirect_stdout(capture),
            self.assertRaisesRegex(RuntimeError, "^JAB_WORKER_FAILED$"),
        ):
            native.run_worker(COMMAND)
        return capture.getvalue()

    def test_extended_worker_diagnostic_preserves_failure(self):
        log = self.run_failed_worker(DIAG + SUFFIX)
        self.assertIn((DIAG + SUFFIX).decode("ascii"), log)
        self.assertIn("RETURN_CODE=2", log)

    def test_extended_worker_rejects_invalid_fields(self):
        for record in (
            DIAG + SUFFIX.replace(b"OPEN_PROCESS", b"SECRET"),
            DIAG + SUFFIX.replace(b"9324", b"0"),
            DIAG + SUFFIX.replace(b"9324", b"4294967296"),
            DIAG + SUFFIX.replace(b"WINERROR=5", b"WINERROR=4294967296"),
            DIAG + SUFFIX + b"; PATH=secret",
            DIAG.replace(b"IDENTITY_QUERY_FAILED", b"TARGET_CHANGED") + SUFFIX,
        ):
            with self.subTest(record=record):
                self.assertEqual(
                    self.run_failed_worker(record),
                    "JAB_WORKER_DIAG; STATUS=NO_STRUCTURED_DIAG; RETURN_CODE=2\n",
                )

    def test_unknown_identity_metadata_not_emitted(self):
        error = OSError("IDENTITY_QUERY_FAILED")
        for metadata in (
            ("SECRET", PID, 5),
            ("OPEN_PROCESS", -1, 5),
            ("OPEN_PROCESS", PID, "secret"),
            ("OPEN_PROCESS", PID, True),
        ):
            setattr(error, "_identity_query", metadata)
            self.assertNotIn("API=", native.diagnostic_fields(error))


if __name__ == "__main__":
    unittest.main()
