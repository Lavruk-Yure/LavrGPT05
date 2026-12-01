"""G05-20B1: персистентність бар'єра, без запуску Gateway."""

import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian
from guardian.guardian_credentials import CredentialStore
from guardian.recovery_cycle import PROFILE, RecoveryCycle
from guardian.tests.test_g05_20 import FakeEnvironment, PATH


class FenceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.fence = AuthFence(self.directory)

    def worker(self, source):
        return subprocess.run(
            [sys.executable, "-c", source, str(self.directory)],
            capture_output=True, timeout=15, check=False,
        )

    def test_explicit_provision(self):
        with self.assertRaises(sqlite3.Error):
            with self.fence:
                self.fail("missing store accepted")
        self.fence.provision()
        with self.fence:
            self.assertFalse(self.fence.pending())
        with self.assertRaises(FileExistsError):
            self.fence.provision()

    def test_arm_and_resolve(self):
        self.fence.provision()
        with self.fence:
            self.fence.arm()
            self.assertTrue(self.fence.pending())
            with self.assertRaisesRegex(RuntimeError, "FENCE_ALREADY_PENDING"):
                self.fence.arm()
            self.fence.resolve_ready()
            self.assertFalse(self.fence.pending())
        with AuthFence(self.directory) as reopened:
            self.assertFalse(reopened.pending())

    def test_crash_persists_and_cannot_resolve(self):
        self.fence.provision()
        result = self.worker(
            "import os, sys\nfrom pathlib import Path\n"
            "from guardian.auth_fence import AuthFence\n"
            "with AuthFence(Path(sys.argv[1])) as fence:\n"
            "    fence.arm()\n    os._exit(17)\n"
        )
        self.assertEqual(result.returncode, 17, result.stderr)
        with self.fence:
            self.assertTrue(self.fence.pending())
            with self.assertRaisesRegex(RuntimeError, "FENCE_OPERATOR_REQUIRED"):
                self.fence.resolve_ready()
            with self.assertRaisesRegex(RuntimeError, "FENCE_ALREADY_PENDING"):
                self.fence.arm()

    def test_pending_store_cannot_be_reprovisioned(self):
        self.fence.provision()
        with self.fence:
            self.fence.arm()
        with self.assertRaises(FileExistsError):
            self.fence.provision()
        with self.fence:
            self.assertTrue(self.fence.pending())

    def test_other_process_lock(self):
        self.fence.provision()
        with self.fence:
            result = self.worker(
                "import sys\nfrom pathlib import Path\n"
                "from guardian.auth_fence import AuthFence\n"
                "try:\n    with AuthFence(Path(sys.argv[1])):\n"
                "        sys.exit(9)\nexcept OSError:\n    sys.exit(17)\n"
            )
            self.assertEqual(result.returncode, 17, result.stderr)

    def test_corrupt_database_blocks(self):
        self.fence.path.write_bytes(b"invalid database")
        with self.assertRaises(sqlite3.Error):
            with self.fence:
                self.fail("corrupt store accepted")

    def test_missing_row_blocks(self):
        self.fence.provision()
        with closing(sqlite3.connect(self.fence.path)) as db, db:
            db.execute("DELETE FROM fence")
        with self.assertRaisesRegex(RuntimeError, "FENCE_STATE_INVALID"):
            with self.fence:
                self.fail("missing row accepted")

    def test_no_secret_schema(self):
        self.fence.provision()
        with self.fence:
            self.fence.arm()
        with closing(sqlite3.connect(self.fence.path)) as db:
            self.assertEqual(db.execute("SELECT * FROM fence").fetchall(), [(1, 1)])
            columns = db.execute("PRAGMA table_info(fence)").fetchall()
            self.assertEqual([column[1] for column in columns], ["id", "pending"])


class DurableCycleTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.fence = AuthFence(self.directory)
        self.fence.provision()
        self.store = CredentialStore()
        self.addCleanup(self.store.close)
        self.store.put(PROFILE, bytearray(b"dummy"), bytearray(b"dummy"))
        self.env = FakeEnvironment()
        self.now = 0
        self.profile = Profile(
            PROFILE, PATH, enabled=True, auto_start=True, auto_recover=True,
            initial_intent=Intent.RUN, missing_grace=1, startup_grace=2,
            retry_base=1, retry_cap=2, stable_seconds=3,
        )

    def cycle(self, fence):
        profiles = {PROFILE: self.profile}
        intent = IntentStore(self.directory / "intent.json", profiles)
        core = Guardian(
            profiles, intent, self.env, 2, lambda *_a, **_kw: None,
            lambda: self.now,
        )
        return RecoveryCycle(core, self.env, self.store, fence=fence)

    def tick(self, cycle, now):
        self.now = now
        return cycle.tick(authorize_submission=True)

    def launch(self, cycle):
        self.tick(cycle, 0)
        self.tick(cycle, 1)
        self.assertEqual(self.env.starts, 1)

    def test_arm_precedes_submit_and_ready_clears(self):
        with self.fence:
            cycle = self.cycle(self.fence)
            self.launch(cycle)
            original = self.env.submit

            def submit(guard, store):
                self.assertTrue(self.fence.pending())
                return original(guard, store)

            with patch.object(self.env, "submit", side_effect=submit):
                self.assertTrue(self.tick(cycle, 2).submitted)
            self.env.observation = Observation.CONNECTED
            self.assertEqual(self.tick(cycle, 3).auth, AuthState.READY)
            self.assertFalse(self.fence.pending())
        with self.fence:
            self.assertFalse(self.fence.pending())

    def test_next_recovery_after_ready(self):
        with self.fence:
            cycle = self.cycle(self.fence)
            self.launch(cycle)
            self.assertTrue(self.tick(cycle, 2).submitted)
            self.env.observation = Observation.CONNECTED
            self.assertEqual(self.tick(cycle, 3).auth, AuthState.READY)
            self.assertFalse(self.fence.pending())
            self.env.target = None
            self.tick(cycle, 10)
            self.tick(cycle, 11)
            self.env.observation = Observation.LOGIN
            self.assertTrue(self.tick(cycle, 12).submitted)
            self.assertTrue(self.fence.pending())
            self.assertEqual((self.env.starts, self.env.submits), (2, 2))

    def test_restart_with_pending_blocks_launch(self):
        with self.fence:
            cycle = self.cycle(self.fence)
            self.launch(cycle)
            self.assertTrue(self.tick(cycle, 2).submitted)
        self.env.target = None
        with AuthFence(self.directory) as reopened:
            cycle = self.cycle(reopened)
            self.assertEqual(self.tick(cycle, 10).auth, AuthState.OPERATOR_REQUIRED)
            self.assertEqual(self.tick(cycle, 100).auth, AuthState.OPERATOR_REQUIRED)
            self.assertEqual((self.env.starts, self.env.submits), (1, 1))

    def test_uncertain_click_keeps_pending(self):
        with self.fence:
            cycle = self.cycle(self.fence)
            self.launch(cycle)
            self.env.reported = False
            self.assertEqual(self.tick(cycle, 2).auth, AuthState.OPERATOR_REQUIRED)
            self.assertTrue(self.fence.pending())

    def test_arm_error_prevents_submit(self):
        with self.fence:
            cycle = self.cycle(self.fence)
            self.launch(cycle)
            with patch.object(self.fence, "arm", side_effect=OSError):
                result = self.tick(cycle, 2)
            self.assertEqual(result.auth, AuthState.OPERATOR_REQUIRED)
            self.assertEqual(self.env.submits, 0)

    def test_resolve_error_keeps_pending(self):
        with self.fence:
            cycle = self.cycle(self.fence)
            self.launch(cycle)
            self.assertTrue(self.tick(cycle, 2).submitted)
            self.env.observation = Observation.CONNECTED
            with patch.object(self.fence, "resolve_ready", side_effect=OSError):
                result = self.tick(cycle, 3)
            self.assertEqual(result.auth, AuthState.OPERATOR_REQUIRED)
            self.assertTrue(self.fence.pending())

    def test_closed_fence_blocks_before_launch(self):
        cycle = self.cycle(self.fence)
        self.assertEqual(self.tick(cycle, 0).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual(self.env.starts, 0)

    def test_stop_keeps_pending(self):
        with self.fence:
            cycle = self.cycle(self.fence)
            self.launch(cycle)
            self.assertTrue(self.tick(cycle, 2).submitted)
            cycle.core.set_intent(PROFILE, Intent.STOP)
            self.assertEqual(self.tick(cycle, 3).auth, AuthState.STOP)
            self.assertTrue(self.fence.pending())

    def test_external_ready_does_not_clear_inherited_pending(self):
        with self.fence:
            cycle = self.cycle(self.fence)
            self.launch(cycle)
            self.assertTrue(self.tick(cycle, 2).submitted)
        self.env.observation = Observation.CONNECTED
        with self.fence:
            cycle = self.cycle(self.fence)
            self.assertEqual(self.tick(cycle, 3).auth, AuthState.OPERATOR_REQUIRED)
            self.assertTrue(self.fence.pending())


if __name__ == "__main__":
    unittest.main()
