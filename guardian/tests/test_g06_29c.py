"""G06-29C: автономний контроль synthetic-only обгортки."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from guardian.auth_fence import AuthFence
from guardian.guardian_credentials import CredentialStore
from guardian.jab_text_smoke import TEST_VALUES
from guardian.tests.g06_29c_native_test_only import PROFILE, guarded_write


class FencedInputTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix="lge-g06-29c-model-")
        self.addCleanup(folder.cleanup)
        self.fence = AuthFence(Path(folder.name))
        self.fence.provision()
        self.addCleanup(self.fence.__exit__, None, None, None)
        self.fence.__enter__()
        self.store = CredentialStore()
        self.addCleanup(self.store.close)
        self.verify = Mock()
        self.writer = Mock(return_value=True)

    def load(self, password=None):
        user = bytearray(TEST_VALUES["Username"], "utf-8")
        secret = bytearray(
            TEST_VALUES["Password"] if password is None else password, "utf-8"
        )
        self.store.put(PROFILE, user, secret)
        self.assertFalse(any(user))
        self.assertFalse(any(secret))

    def write(self, *, clear=False):
        return guarded_write(
            self.store,
            self.fence,
            self.verify,
            self.writer,
            1,
            2,
            "Username",
            clear=clear,
        )

    def test_valid_fixture_pending(self):
        self.load()
        self.fence.arm()
        self.assertTrue(self.write())
        self.writer.assert_called_once_with(1, 2, "Username", clear=False)
        self.assertEqual(self.verify.call_count, 2)

    def test_unarmed_blocks(self):
        self.load()
        with self.assertRaisesRegex(RuntimeError, "TEMP_FENCE_PENDING_REQUIRED"):
            self.write()
        self.writer.assert_not_called()

    def test_missing_fixture_blocks(self):
        self.fence.arm()
        with self.assertRaises(LookupError):
            self.write()
        self.writer.assert_not_called()

    def test_wrong_fixture_blocks(self):
        self.load("OtherSyntheticValue")
        self.fence.arm()
        with self.assertRaisesRegex(RuntimeError, "SYNTHETIC_FIXTURE_REQUIRED"):
            self.write()
        self.writer.assert_not_called()
        self.assertTrue(self.fence.pending())

    def test_recheck_failure_blocks(self):
        self.load()
        self.fence.arm()
        self.verify.side_effect = [None, RuntimeError("IDENTITY_CHANGED")]
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            self.write()
        self.writer.assert_not_called()
        self.assertTrue(self.fence.pending())

    def test_clear_without_credentials(self):
        self.fence.arm()
        self.assertTrue(self.write(clear=True))
        self.writer.assert_called_once_with(1, 2, "Username", clear=True)
        self.assertTrue(self.fence.pending())

    def test_write_error_pending(self):
        self.load()
        self.fence.arm()
        self.writer.side_effect = RuntimeError("MOCK_WRITE_ERROR")
        with self.assertRaisesRegex(RuntimeError, "MOCK_WRITE_ERROR"):
            self.write()
        self.assertTrue(self.fence.pending())


if __name__ == "__main__":
    unittest.main()
