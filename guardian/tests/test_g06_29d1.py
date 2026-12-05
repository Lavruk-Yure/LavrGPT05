"""G06-29D1: автономна перевірка передавання RAM_ONLY fixtures."""

import ctypes as c
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from guardian.auth_fence import AuthFence
from guardian.guardian_credentials import CredentialStore
from guardian.jab_text_smoke import TEST_VALUES
from guardian.tests.g06_29d_transfer_test_only import PROFILE, transfer_fixture


class TransferTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="lge-g06-29d1-")
        self.addCleanup(folder.cleanup)
        self.fence = AuthFence(Path(folder.name))
        self.fence.provision()
        self.fence.__enter__()
        self.addCleanup(self.fence.__exit__, None, None, None)
        self.store = CredentialStore()
        self.addCleanup(self.store.close)
        self.verify = Mock()
        self.buffers = []
        self.writer = Mock(side_effect=self.receive)
        self.expected = ""

    def receive(self, vm, ref, buffer):
        self.buffers.append(buffer)
        self.assertEqual((vm, ref), (1, 2))
        self.assertEqual(buffer.value, self.expected)
        return True

    def load(self, password=None):
        user = bytearray(TEST_VALUES["Username"], "ascii")
        secret = bytearray(
            TEST_VALUES["Password"] if password is None else password, "ascii"
        )
        self.store.put(PROFILE, user, secret)
        self.assertFalse(any(user))
        self.assertFalse(any(secret))

    def transfer(self, name="Username", *, clear=False):
        self.expected = "" if clear else TEST_VALUES.get(name, "")
        return transfer_fixture(
            self.store, self.fence, self.verify, self.writer, 1, 2, name, clear=clear
        )

    def assert_wiped(self):
        self.assertTrue(self.buffers)
        for buffer in self.buffers:
            self.assertEqual(
                c.string_at(c.addressof(buffer), c.sizeof(buffer)),
                bytes(c.sizeof(buffer)),
            )

    def test_username_and_password_transfer(self):
        self.load()
        self.fence.arm()
        self.assertTrue(self.transfer())
        self.assertTrue(self.transfer("Password"))
        self.assertEqual(self.writer.call_count, 2)
        self.assert_wiped()
        self.store.clear(PROFILE)
        self.assertFalse(self.store.has_credentials(PROFILE))

    def test_clear_without_credentials(self):
        self.fence.arm()
        self.assertTrue(self.transfer("Password", clear=True))
        self.assert_wiped()

    def test_missing_fixture(self):
        self.fence.arm()
        with self.assertRaises(LookupError):
            self.transfer()
        self.writer.assert_not_called()

    def test_wrong_fixture(self):
        self.load("OtherSyntheticValue")
        self.fence.arm()
        with self.assertRaisesRegex(RuntimeError, "SYNTHETIC_FIXTURE_REQUIRED"):
            self.transfer()
        self.writer.assert_not_called()

    def test_unknown_field(self):
        self.load()
        self.fence.arm()
        with self.assertRaisesRegex(RuntimeError, "TEST_FIELD_INVALID"):
            self.transfer("Other")
        self.writer.assert_not_called()

    def test_unarmed(self):
        self.load()
        with self.assertRaisesRegex(RuntimeError, "TEMP_FENCE_PENDING_REQUIRED"):
            self.transfer()
        self.writer.assert_not_called()

    def test_second_recheck_blocks(self):
        self.load()
        self.fence.arm()
        self.verify.side_effect = [None, RuntimeError("IDENTITY_CHANGED")]
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            self.transfer()
        self.writer.assert_not_called()
        self.assertTrue(self.fence.pending())

    def test_native_false_wipes(self):
        self.load()
        self.fence.arm()

        def fail(vm, ref, buffer):
            self.receive(vm, ref, buffer)
            return False

        self.writer.side_effect = fail
        self.assertFalse(self.transfer())
        self.assert_wiped()
        self.assertTrue(self.fence.pending())

    def test_native_exception_wipes(self):
        self.load()
        self.fence.arm()

        def fail(vm, ref, buffer):
            self.receive(vm, ref, buffer)
            raise RuntimeError("MOCK_WRITE_ERROR")

        self.writer.side_effect = fail
        with self.assertRaisesRegex(RuntimeError, "MOCK_WRITE_ERROR"):
            self.transfer("Password")
        self.assert_wiped()
        self.assertTrue(self.fence.pending())
        self.store.clear(PROFILE)
        self.assertFalse(self.store.has_credentials(PROFILE))


if __name__ == "__main__":
    unittest.main()
