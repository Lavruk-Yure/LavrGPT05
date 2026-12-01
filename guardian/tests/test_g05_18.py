"""Перевірки універсальної ідентичності G05-18."""

import os
import unittest
from dataclasses import replace
from pathlib import Path

from guardian.process_identity import (
    IdentityGuard, NativeIdentity, WindowsIdentityAPI,
)
from guardian.guardian_config import executable_key
from guardian.process_monitor import current_session_id

PATH = r"C:\Jts\ibgateway\1050\ibgateway.exe"
OWNER = NativeIdentity(1, r"C:\Guardian\Guardian.exe", 2, 100, b"user-a")
TARGET = NativeIdentity(2, PATH, 2, 200, b"user-a")


class FakeIdentity:
    def __init__(self):
        self.entries = {1: OWNER, 2: TARGET}

    def read(self, pid):
        return self.entries[pid]


class G0518Tests(unittest.TestCase):
    def setUp(self):
        self.api = FakeIdentity()

    def guard(self):
        return IdentityGuard(self.api, "IB_GATEWAY", PATH, 2, owner_pid=1)

    def test_same_user_and_session(self):
        self.assertEqual(self.guard().verify(), TARGET)

    def test_foreign_user(self):
        self.api.entries[2] = replace(TARGET, sid=b"user-b")
        with self.assertRaisesRegex(RuntimeError, "FOREIGN_USER"):
            self.guard()

    def test_foreign_session(self):
        self.api.entries[2] = replace(TARGET, session_id=3)
        with self.assertRaisesRegex(RuntimeError, "FOREIGN_SESSION"):
            self.guard()

    def test_session_zero(self):
        self.api.entries[1] = replace(OWNER, session_id=0)
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_INVALID"):
            self.guard()

    def test_wrong_executable(self):
        self.api.entries[2] = replace(TARGET, executable=r"D:\ibgateway.exe")
        with self.assertRaisesRegex(RuntimeError, "TARGET_PATH_MISMATCH"):
            self.guard()

    def test_reused_pid(self):
        guard = self.guard()
        self.api.entries[2] = replace(TARGET, created=201)
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            guard.verify()

    def test_owner_changed(self):
        guard = self.guard()
        self.api.entries[1] = replace(OWNER, created=101)
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            guard.verify()

    def test_unavailable_identity(self):
        guard = self.guard()
        del self.api.entries[2]
        with self.assertRaises(KeyError):
            guard.verify()

    def test_sid_not_in_repr(self):
        self.assertNotIn("user-a", repr(TARGET))


@unittest.skipUnless(os.name == "nt", "Native Windows")
class NativeG0518Tests(unittest.TestCase):
    def test_current_process_token_and_creation(self):
        api = WindowsIdentityAPI()
        first = api.read(os.getpid())
        self.assertEqual(first, api.read(os.getpid()))
        self.assertEqual(first.session_id, current_session_id())
        self.assertGreater(first.session_id, 0)
        self.assertGreater(first.created, 0)
        self.assertTrue(first.sid)
        self.assertTrue(Path(first.executable).is_file())
        self.assertTrue(executable_key(first.executable))


if __name__ == "__main__":
    unittest.main()
