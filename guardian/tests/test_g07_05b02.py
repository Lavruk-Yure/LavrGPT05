"""TEST_ONLY: STOP у точці dispatch модельного START/Submit, без native I/O."""

import tempfile
import time
import unittest
from pathlib import Path
from threading import Event
from unittest.mock import Mock

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState
from guardian.guardian_config import Intent, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.recovery_cycle import PROFILE, CycleResult, RecoveryCycle
from guardian.recovery_permission import ActionDenied, RecoveryPermission
from guardian.recovery_pump import RecoveryPump
from guardian.tests.test_g05_20 import FakeEnvironment, PATH


class PermissionTests(unittest.TestCase):
    def setUp(self):
        self.permission = RecoveryPermission()
        self.lease = self.permission.enable()
        self.assertIsNotNone(self.lease)

    def collect(self, pump):
        deadline = time.monotonic() + 5
        while pump.busy and time.monotonic() < deadline:
            result = pump.poll()
            if not pump.busy:
                return result
            time.sleep(0.005)
        self.fail('PUMP_DRAIN_TIMEOUT')

    def cleanup_pump(self, pump):
        pump.stop()
        if pump.busy:
            self.collect(pump)
        self.assertTrue(pump.close())

    def run_blocked(self, tick, entered, release):
        pump = RecoveryPump(tick)
        self.addCleanup(self.cleanup_pump, pump)
        self.addCleanup(release.set)
        self.assertTrue(pump.enable())
        self.assertTrue(pump.pulse())
        self.assertTrue(entered.wait(5))
        return pump

    @staticmethod
    def pause(entered, release):
        entered.set()
        if not release.wait(5):
            raise RuntimeError('FIXTURE_TIMEOUT')

    def model(self):
        env = FakeEnvironment()
        clock = Mock(return_value=0)
        profile = Profile(PROFILE, PATH, enabled=True, auto_start=True,
                          auto_recover=True, initial_intent=Intent.RUN,
                          missing_grace=1, startup_grace=2, retry_base=1,
                          stable_seconds=3)
        intents = Mock()
        intents.load.return_value = {PROFILE: Intent.RUN}
        core = Guardian({PROFILE: profile}, intents, env, 2,
                        lambda *_a, **_kw: None, clock)
        store = CredentialStore()
        self.addCleanup(store.close)
        store.put(PROFILE, bytearray(b'fixture'), bytearray(b'fixture'))
        return env, core, store, clock

    def test_stop_during_inventory_denies_start(self):
        env, core, store, clock = self.model()
        cycle = RecoveryCycle(core, env, store)
        self.assertEqual(cycle.tick().process, State.MISSING_GRACE)
        clock.return_value = 1
        entered, release = Event(), Event()
        snapshot, start = env.snapshot, Mock(wraps=env.start)

        def inventory():
            self.pause(entered, release)
            return snapshot()

        env.snapshot = inventory
        env.start = lambda path: self.permission.dispatch(
            self.lease, lambda: start(path))
        pump = self.run_blocked(cycle.tick, entered, release)
        self.permission.stop()
        pump.stop()
        release.set()
        self.assertIsNone(self.collect(pump))
        start.assert_not_called()
        self.assertEqual(env.starts, 0)

    def test_stop_during_observation_denies_submit_keeps_fence(self):
        env, core, store, _clock = self.model()
        env.start(PATH)  # Модель процесу, без реального запуску.
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fence = AuthFence(Path(tmp.name))
        fence.provision()
        cycle = RecoveryCycle(core, env, store, fence=fence)
        entered, release = Event(), Event()
        observe, submit = env.observe, Mock(wraps=env.submit)

        def observation(guard):
            self.pause(entered, release)
            return observe(guard)

        env.observe = observation
        env.submit = lambda guard, credentials: self.permission.dispatch(
            self.lease, lambda: submit(guard, credentials))
        results = []

        def tick():
            with fence:
                result = cycle.tick(authorize_submission=True)
                results.append(result)
                return result

        pump = self.run_blocked(tick, entered, release)
        self.permission.stop()
        pump.stop()
        release.set()
        self.assertIsNone(self.collect(pump))
        submit.assert_not_called()
        self.assertEqual(env.submits, 0)
        self.assertEqual(results[0].auth, AuthState.OPERATOR_REQUIRED)
        with fence:
            self.assertTrue(fence.pending())

    def test_inflight_stop_and_stale_lease(self):
        entered, release = Event(), Event()
        action = Mock(side_effect=lambda: self.pause(entered, release))
        lease = self.lease

        def tick():
            self.permission.dispatch(lease, action)
            return CycleResult(State.RUNNING, AuthState.READY)

        pump = self.run_blocked(tick, entered, release)
        denied = Mock()
        with self.assertRaises(ActionDenied):
            self.permission.dispatch(lease, denied)
        self.permission.stop()
        pump.stop()
        self.assertIsNone(self.permission.enable())
        with self.assertRaises(ActionDenied):
            self.permission.dispatch(lease, denied)
        release.set()
        self.assertIsNone(self.collect(pump))
        action.assert_called_once()
        fresh = self.permission.enable()
        self.assertIsNotNone(fresh)
        self.assertIsNot(fresh, lease)
        with self.assertRaises(ActionDenied):
            self.permission.dispatch(lease, denied)
        denied.assert_not_called()
        self.assertEqual(self.permission.dispatch(fresh, lambda: 42), 42)

    def test_uncertain_action_latches(self):
        action = Mock(side_effect=RuntimeError('FIXTURE_UNCERTAIN'))
        with self.assertRaises(RuntimeError):
            self.permission.dispatch(self.lease, action)
        self.permission.stop()
        self.assertIsNone(self.permission.enable())
        with self.assertRaises(ActionDenied):
            self.permission.dispatch(self.lease, action)
        action.assert_called_once()


if __name__ == '__main__':
    unittest.main()
