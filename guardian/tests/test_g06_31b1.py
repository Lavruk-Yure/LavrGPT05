"""G06-31B1: реальні RAM_ONLY і AuthFence, модельний запис JAB."""

import ctypes as c
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from guardian.auth_fence import AuthFence
from guardian.guardian_credentials import CredentialStore
from guardian.jab_protected_input import MAX_FIELD, transfer_field


class ProtectedInputTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.fence = AuthFence(Path(folder))
        self.fence.provision()
        self.enterContext(self.fence)
        self.store = self.enterContext(CredentialStore())
        self.verify = Mock()
        self.buffers = []
        self.expected = ""
        self.writer = Mock(side_effect=self.receive)

    def receive(self, vm, ref, buffer):
        self.assertEqual((vm, ref), (1, 2))
        self.assertTrue(self.fence.pending())
        self.assertEqual(buffer.value, self.expected)
        self.buffers.append(buffer)
        return True

    def load(self, profile, user="test-user", password="test-secret"):
        source_user = bytearray(user, "ascii")
        source_password = bytearray(password, "ascii")
        self.store.put(profile, source_user, source_password)
        self.assertFalse(any(source_user))
        self.assertFalse(any(source_password))

    def write(self, profile="TWS", field="Username", *, clear=False):
        return transfer_field(
            self.store,
            self.fence,
            self.verify,
            self.writer,
            1,
            2,
            field,
            profile=profile,
            clear=clear,
        )

    def assert_wiped(self):
        self.assertTrue(self.buffers)
        for buffer in self.buffers:
            size = c.sizeof(buffer)
            self.assertEqual(c.string_at(c.addressof(buffer), size), bytes(size))

    def test_profile_isolation(self):
        self.load("TWS", "tws-user", "tws-secret")
        self.load("IB_GATEWAY", "gateway-user", "gateway-secret")
        self.fence.arm()
        for profile, prefix in (("TWS", "tws"), ("IB_GATEWAY", "gateway")):
            for field, suffix in (("Username", "user"), ("Password", "secret")):
                self.expected = f"{prefix}-{suffix}"
                self.assertTrue(self.write(profile, field))
        self.assertEqual(self.writer.call_count, 4)
        self.assertEqual(self.verify.call_count, 8)
        self.assert_wiped()

    def test_no_fallback_to_other_profile(self):
        self.load("IB_GATEWAY")
        self.fence.arm()
        with self.assertRaises(LookupError):
            self.write("TWS")
        self.writer.assert_not_called()

    def test_unknown_profile_blocks_even_clear(self):
        self.fence.arm()
        with self.assertRaisesRegex(RuntimeError, "TRANSFER_PROFILE_UNKNOWN"):
            self.write("LGE", clear=True)
        self.verify.assert_not_called()
        self.writer.assert_not_called()

    def test_unarmed_blocks(self):
        self.load("TWS")
        with self.assertRaisesRegex(RuntimeError, "TRANSFER_BLOCKED"):
            self.write()
        self.verify.assert_not_called()
        self.writer.assert_not_called()

    def test_context_change_blocks(self):
        self.load("TWS")
        self.fence.arm()
        self.verify.side_effect = [None, RuntimeError("IDENTITY_CHANGED")]
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            self.write()
        self.writer.assert_not_called()
        self.assertTrue(self.fence.pending())

    def test_pending_lost_after_context_check(self):
        self.load("TWS")
        self.fence.arm()

        # Модель втрати PENDING; реальний fence, лише тимчасове сховище.
        def verify_context():
            if self.verify.call_count == 2:
                self.fence.resolve_ready()

        self.verify.side_effect = verify_context
        with self.assertRaisesRegex(RuntimeError, "FENCE_PENDING_REQUIRED"):
            self.write()
        self.writer.assert_not_called()

    def test_clear_without_credentials(self):
        self.fence.arm()
        self.assertTrue(self.write(clear=True))
        self.assert_wiped()
        self.assertFalse(self.store.has_credentials("TWS"))

    def test_maximum_length(self):
        self.expected = "x" * MAX_FIELD
        self.load("TWS", self.expected)
        self.fence.arm()
        self.assertTrue(self.write())
        self.assert_wiped()


if __name__ == "__main__":
    unittest.main()
