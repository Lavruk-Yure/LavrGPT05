"""G05-20A: наскрізний модельний цикл; Gateway не запускається."""

import tempfile
import unittest
from pathlib import Path

from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.process_identity import IdentityGuard, NativeIdentity
from guardian.process_monitor import ProcessIdentity
from guardian.recovery_cycle import PROFILE, RecoveryCycle


PATH = r"C:\Jts\ibgateway\1050\ibgateway.exe"
OWNER = NativeIdentity(1, r"C:\Python\python.exe", 2, 1, b"owner")


class FakeEnvironment:
    def __init__(self):
        self.target = None
        self.starts = 0
        self.submits = 0
        self.observation = Observation.LOGIN
        self.reported = True
        self.owned = True
        self.fail_inventory = False
        self.fail_submit = False

    def snapshot(self):
        if self.fail_inventory:
            raise OSError("inventory")
        if self.target is None:
            return []
        target = self.target
        return [ProcessIdentity(target.pid, target.executable, target.session_id)]

    def start(self, executable):
        if executable != PATH or self.target is not None:
            raise RuntimeError("launch conflict")
        self.starts += 1
        self.target = NativeIdentity(42, PATH, 2, self.starts + 1, b"owner")

    def read(self, pid):
        if pid == OWNER.pid:
            return OWNER
        if self.target is None or self.target.pid != pid:
            raise OSError("missing")
        return self.target

    def bind(self, pid):
        return IdentityGuard(self, PROFILE, PATH, pid, owner_pid=OWNER.pid)

    def launched_here(self, guard):
        return self.owned and self.starts > 0 and guard.target == self.target

    def observe(self, guard):
        guard.verify()
        return self.observation

    def submit(self, guard, store):
        guard.verify()
        with store.borrow(PROFILE) as (user, password):
            if not user or not password:
                raise RuntimeError("empty")
        self.submits += 1
        if self.fail_submit:
            raise RuntimeError("uncertain")
        return self.reported


class G0520Tests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = CredentialStore()
        self.addCleanup(self.store.close)
        self.store.put(PROFILE, bytearray(b"dummy"), bytearray(b"dummy"))
        self.env = FakeEnvironment()
        self.now = 0
        profile = Profile(
            PROFILE, PATH, enabled=True, auto_start=True, auto_recover=True,
            initial_intent=Intent.RUN, missing_grace=1, startup_grace=2,
            retry_base=1, retry_cap=2, stable_seconds=3,
        )
        profiles = {PROFILE: profile}
        store = IntentStore(Path(self.tmp.name) / "intent.json", profiles)
        self.core = Guardian(
            profiles, store, self.env, 2, lambda *_a, **_kw: None,
            lambda: self.now,
        )
        self.cycle = RecoveryCycle(self.core, self.env, self.store, auth_timeout=5)

    def tick(self, now, arm=True):
        self.now = now
        return self.cycle.tick(authorize_submission=arm)

    def launch(self):
        self.assertEqual(self.tick(0).process, State.MISSING_GRACE)
        self.assertEqual(self.tick(1).process, State.STARTING)

    def ready(self):
        self.launch()
        self.assertTrue(self.tick(2).submitted)
        self.env.observation = Observation.CONNECTED
        self.assertEqual(self.tick(3).auth, AuthState.READY)

    def test_start_auth_ready_and_recover_reused_pid(self):
        self.ready()
        self.env.target = None
        self.assertEqual(self.tick(10).process, State.MISSING_GRACE)
        self.assertEqual(self.tick(11).process, State.STARTING)
        self.env.observation = Observation.LOGIN
        self.assertTrue(self.tick(12).submitted)
        self.env.observation = Observation.CONNECTED
        self.assertEqual(self.tick(13).auth, AuthState.READY)
        self.assertEqual((self.env.starts, self.env.submits), (2, 2))

    def test_stop_blocks_launch_and_auth(self):
        self.core.set_intent(PROFILE, Intent.STOP)
        self.assertEqual(self.tick(0).auth, AuthState.STOP)
        self.assertEqual((self.env.starts, self.env.submits), (0, 0))

    def test_stop_during_login_prevents_resume(self):
        self.launch()
        self.assertTrue(self.tick(2).submitted)
        self.core.set_intent(PROFILE, Intent.STOP)
        self.assertEqual(self.tick(3).auth, AuthState.STOP)
        self.core.set_intent(PROFILE, Intent.RUN)
        self.assertEqual(self.tick(4).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual(self.env.submits, 1)

    def test_wait_credentials(self):
        self.store.clear(PROFILE)
        self.launch()
        self.assertEqual(self.tick(2).auth, AuthState.WAIT_CREDENTIALS)
        self.assertEqual(self.env.submits, 0)

    def test_no_permission(self):
        self.launch()
        self.assertEqual(self.tick(2, arm=False).auth, AuthState.WAIT_LOGIN)
        self.assertEqual(self.env.submits, 0)

    def test_adopted_process_not_authorized(self):
        self.env.target = NativeIdentity(42, PATH, 2, 2, b"owner")
        self.assertEqual(self.tick(0).auth, AuthState.WAIT_LOGIN)
        self.assertEqual(self.env.submits, 0)

    def test_disconnect_does_not_restart(self):
        self.ready()
        self.env.observation = Observation.DISCONNECTED
        self.assertEqual(self.tick(100).auth, AuthState.WAIT_BROKER)
        self.assertEqual((self.env.starts, self.env.submits), (1, 1))

    def test_uncertain_click_blocks_even_after_process_loss(self):
        self.launch()
        self.env.reported = False
        self.assertEqual(self.tick(2).auth, AuthState.OPERATOR_REQUIRED)
        self.env.target = None
        self.assertEqual(self.tick(100).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual((self.env.starts, self.env.submits), (1, 1))

    def test_exception_in_submit_latches(self):
        self.launch()
        self.env.fail_submit = True
        self.assertEqual(self.tick(2).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual(self.tick(3).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual(self.env.submits, 1)

    def test_missing_during_pending_blocks_restart(self):
        self.launch()
        self.assertTrue(self.tick(2).submitted)
        self.env.target = None
        self.assertEqual(self.tick(100).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual(self.env.starts, 1)

    def test_pending_does_not_tick_launcher(self):
        self.launch()
        self.assertTrue(self.tick(2).submitted)
        self.env.observation = Observation.WAIT_API
        self.assertEqual(self.tick(3).auth, AuthState.WAIT_API)
        self.assertEqual(self.env.starts, 1)
        self.assertEqual(self.core.runtime[PROFILE].running_since, 2)

    def test_retired_identity_cannot_return(self):
        self.ready()
        previous = self.env.target
        self.env.target = None
        self.tick(10)
        self.env.target = previous
        self.env.observation = Observation.LOGIN
        self.assertEqual(self.tick(11).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual(self.env.submits, 1)

    def test_auth_timeout_no_retry(self):
        self.launch()
        self.assertTrue(self.tick(2).submitted)
        self.assertEqual(self.tick(7).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual(self.env.submits, 1)

    def test_unknown_inventory_no_start(self):
        self.env.fail_inventory = True
        self.assertEqual(self.tick(0).auth, AuthState.UNKNOWN)
        self.assertEqual(self.env.starts, 0)

    def test_foreign_sid_blocks(self):
        self.env.target = NativeIdentity(42, PATH, 2, 2, b"foreign")
        self.assertEqual(self.tick(0).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual(self.env.submits, 0)

    def test_identity_replacement_without_loss_blocks(self):
        self.ready()
        self.env.target = NativeIdentity(42, PATH, 2, 99, b"owner")
        self.assertEqual(self.tick(4).auth, AuthState.OPERATOR_REQUIRED)
        self.assertEqual(self.env.submits, 1)

    def test_mfa_wait_no_repeat(self):
        self.launch()
        self.assertTrue(self.tick(2).submitted)
        self.env.observation = Observation.MFA
        self.assertEqual(self.tick(3).auth, AuthState.WAIT_AUTH)
        self.assertEqual(self.env.submits, 1)


if __name__ == "__main__":
    unittest.main()
