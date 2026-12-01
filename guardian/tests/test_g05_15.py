"""G05-15: guarded single submission and passive observation."""

import contextlib
import ctypes
import io
import unittest
from types import SimpleNamespace

from guardian.guardian_credentials import CredentialStore
from guardian.jab_paper_auth import (
    FIELDS,
    PROFILE,
    ActionsToDo,
    observe_port,
    submit_once,
)
from guardian.tests.test_g05_13 import REFS, FakeSmoke


class FakePaper(FakeSmoke):
    def __init__(self):
        super().__init__()
        self.clicks = 0
        self.click_ok = True
        self.fail_write = None

    @staticmethod
    def actions(_vm, _ref):
        return ("click",)

    def write(self, _vm, ref, value):
        field_name = next(key for key, val in REFS.items() if val == ref)
        self.values[field_name] = str(value, "utf-8")
        self.writes.append((field_name, not value))
        return not value or self.fail_write != field_name

    def click(self, _vm, _ref):
        self.clicks += 1
        return self.click_ok


class G0515Tests(unittest.TestCase):
    @staticmethod
    def execute(api, verify=lambda: None):
        with CredentialStore() as store:
            store.put(PROFILE, bytearray(b"fake-user"), bytearray(b"fake-pass"))
            with contextlib.redirect_stdout(io.StringIO()) as output:
                submit_once(api, 1, REFS, verify, store, wait_seconds=0)
            return output.getvalue()

    def test_actions_abi(self):
        self.assertEqual(ctypes.sizeof(ActionsToDo), 16388)
        self.assertEqual(ActionsToDo.actions.offset, 4)

    def test_single_click(self):
        api = FakePaper()
        output = self.execute(api)
        self.assertEqual(api.clicks, 1)
        self.assertEqual(api.writes, [(field_name, False) for field_name in FIELDS])
        self.assertNotIn("fake-user", output)
        self.assertNotIn("fake-pass", output)

    def test_live_rejected(self):
        api = FakePaper()
        api.paper = False
        with self.assertRaisesRegex(RuntimeError, "PAPER_MODE_REQUIRED"):
            self.execute(api)
        self.assertFalse(api.writes)
        self.assertEqual(api.clicks, 0)

    def test_existing_fields_rejected(self):
        api = FakePaper()
        api.values = dict.fromkeys(FIELDS, "existing")
        with self.assertRaisesRegex(RuntimeError, "ALREADY_ENABLED"):
            self.execute(api)
        self.assertFalse(api.writes)
        self.assertEqual(api.clicks, 0)

    def test_failed_write_clears(self):
        api = FakePaper()
        api.fail_write = "Password"
        with self.assertRaisesRegex(RuntimeError, "FIELD_SET_FAILED"):
            self.execute(api)
        self.assertFalse(any(api.values.values()))
        self.assertEqual(api.clicks, 0)

    def test_button_never_enabled_clears(self):
        api = FakePaper()
        api.ignore_button = True
        with self.assertRaisesRegex(RuntimeError, "LOGIN_BUTTON_NOT_ENABLED"):
            self.execute(api)
        self.assertFalse(any(api.values.values()))
        self.assertEqual(api.clicks, 0)

    def test_uncertain_click_never_retried_or_cleared(self):
        api = FakePaper()
        api.click_ok = False
        with self.assertRaisesRegex(RuntimeError, "CLICK_OUTCOME_UNKNOWN"):
            self.execute(api)
        self.assertEqual(api.clicks, 1)
        self.assertEqual(len(api.writes), 2)

    def test_identity_blocks_write(self):
        api = FakePaper()

        def fail():
            raise RuntimeError("TARGET_CHANGED")

        with self.assertRaisesRegex(RuntimeError, "TARGET_CHANGED"):
            self.execute(api, fail)
        self.assertFalse(api.writes)

    def test_port_observation(self):
        target = SimpleNamespace(pid=12)
        for paper_status, expected in (
            ("NOT_LISTENING", "WAIT_AUTH_OR_API"),
            ("LISTENING_OWNED", "PAPER_LISTENER_OBSERVED"),
        ):
            with self.subTest(status=paper_status):
                backend = SimpleNamespace(
                    listener_status=lambda port, _pid: (
                        "NOT_LISTENING" if port == 4001 else paper_status
                    )
                )
                self.assertEqual(
                    observe_port(backend, target, lambda: None, wait_seconds=0),
                    expected,
                )

    def test_live_listener_blocks(self):
        backend = SimpleNamespace(
            listener_status=lambda _port, _pid: ("LISTENING_OWNED")
        )
        with self.assertRaisesRegex(RuntimeError, "LIVE_PORT_NOT_CLEAR"):
            observe_port(backend, SimpleNamespace(pid=12), lambda: None, wait_seconds=0)

    def test_foreign_listener_blocks(self):
        backend = SimpleNamespace(
            listener_status=lambda port, _pid: (
                "NOT_LISTENING" if port == 4001 else "LISTENER_CONFLICT"
            )
        )
        with self.assertRaisesRegex(RuntimeError, "PAPER_PORT_CONFLICT"):
            observe_port(backend, SimpleNamespace(pid=12), lambda: None, wait_seconds=0)


if __name__ == "__main__":
    unittest.main()
