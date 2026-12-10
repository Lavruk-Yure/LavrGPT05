"""G06-31E1: модельний recovery TWS; без запуску EXE або брокерських запитів."""

import tempfile
import unittest
from pathlib import Path

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.process_identity import IdentityGuard, NativeIdentity
from guardian.recovery_cycle import PROFILE, RecoveryCycle
from guardian.tests.test_g05_20 import FakeEnvironment, OWNER

TWS = "TWS"
PATH = r"C:\Jts\tws.exe"


class TwsEnvironment(FakeEnvironment):
    def __init__(self):
        super().__init__()
        self.guard_profile = TWS

    def start(self, executable):
        if executable != PATH or self.target is not None:
            raise RuntimeError("launch conflict")
        self.starts += 1
        self.target = NativeIdentity(42, PATH, 2, self.starts + 1, b"owner")

    def bind(self, pid):
        return IdentityGuard(self, self.guard_profile, PATH, pid, owner_pid=OWNER.pid)

    def submit(self, guard, store):
        guard.verify()
        with store.borrow(TWS) as (user, password):
            if not user or not password:
                raise RuntimeError("empty")
        self.submits += 1
        return self.reported


class TwsRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        directory = Path(temp.name)
        self.store = CredentialStore()
        self.addCleanup(self.store.close)
        self.store.put(TWS, bytearray(b"dummy"), bytearray(b"dummy"))
        self.env = TwsEnvironment()
        self.now = 0
        profile = Profile(
            TWS, PATH, enabled=True, auto_start=True, auto_recover=True,
            initial_intent=Intent.RUN, missing_grace=1, startup_grace=2,
            retry_base=1, retry_cap=2, stable_seconds=3,
        )
        profiles = {TWS: profile}
        intents = IntentStore(directory / "intent.json", profiles)
        self.core = Guardian(
            profiles, intents, self.env, 2, lambda *_a, **_kw: None,
            lambda: self.now,
        )
        self.fence = AuthFence(directory)
        self.fence.provision()
        self.fence.__enter__()
        self.addCleanup(self.fence.__exit__, None, None, None)
        self.cycle = RecoveryCycle(
            self.core, self.env, self.store, profile=TWS, fence=self.fence,
        )

    def tick(self, now, *, allowed=True):
        self.now = now
        return self.cycle.tick(authorize_submission=allowed)

    def launch(self):
        self.assertEqual(self.tick(0).process, State.MISSING_GRACE)
        self.assertEqual(self.tick(1).process, State.STARTING)

    def test_tws_cycle_ready(self):
        self.launch()
        self.assertTrue(self.tick(2).submitted)
        self.assertTrue(self.fence.pending())
        self.env.observation = Observation.CONNECTED
        self.assertEqual(self.tick(3).auth, AuthState.READY)
        self.assertFalse(self.fence.pending())
        self.assertEqual(self.env.submits, 1)

    def test_gateway_credentials_not_used_for_tws(self):
        self.store.clear(TWS)
        self.store.put(PROFILE, bytearray(b"dummy"), bytearray(b"dummy"))
        self.launch()
        self.assertEqual(self.tick(2).auth, AuthState.WAIT_CREDENTIALS)
        self.assertEqual(self.env.submits, 0)
        self.assertFalse(self.fence.pending())

    def test_wrong_guard_profile_blocks(self):
        self.env.guard_profile = PROFILE
        self.launch()
        self.assertEqual(self.tick(2).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual(self.env.submits, 0)
        self.assertFalse(self.fence.pending())

    def test_tws_requires_fence(self):
        with self.assertRaisesRegex(ValueError, "TWS_FENCE_REQUIRED"):
            RecoveryCycle(self.core, self.env, self.store, profile=TWS)

    def test_default_gateway_rejects_tws_core(self):
        with self.assertRaisesRegex(ValueError, "SINGLE_GATEWAY_PROFILE_REQUIRED"):
            RecoveryCycle(self.core, self.env, self.store, fence=self.fence)

    def test_unknown_profile_rejected(self):
        with self.assertRaisesRegex(ValueError, "UNSUPPORTED_RECOVERY_PROFILE"):
            RecoveryCycle(self.core, self.env, self.store, profile="LGE")

    def test_multi_profile_core_rejected(self):
        self.core.profiles[PROFILE] = Profile(PROFILE, None)
        with self.assertRaisesRegex(ValueError, "SINGLE_TWS_PROFILE_REQUIRED"):
            RecoveryCycle(
                self.core, self.env, self.store, profile=TWS, fence=self.fence,
            )

    def test_inherited_pending_blocks_launch(self):
        self.fence.arm()
        self.assertEqual(self.tick(0).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual((self.env.starts, self.env.submits), (0, 0))
        self.assertTrue(self.fence.pending())

    def test_process_loss_pending_no_restart(self):
        self.launch()
        self.assertTrue(self.tick(2).submitted)
        self.env.target = None
        self.assertEqual(self.tick(100).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual((self.env.starts, self.env.submits), (1, 1))
        self.assertTrue(self.fence.pending())

    def test_stop_no_launch(self):
        self.core.set_intent(TWS, Intent.STOP)
        self.assertEqual(self.tick(0).auth, AuthState.STOP)
        self.assertEqual((self.env.starts, self.env.submits), (0, 0))

    def test_no_permission(self):
        self.launch()
        self.assertEqual(self.tick(2, allowed=False).auth, AuthState.WAIT_LOGIN)
        self.assertEqual(self.env.submits, 0)
        self.assertFalse(self.fence.pending())


if __name__ == "__main__":
    unittest.main()
