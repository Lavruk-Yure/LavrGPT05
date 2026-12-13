"""TEST_ONLY: серіалізація tick, STOP/Exit і реальний модельний RecoveryCycle."""

import time
import unittest
from threading import Event, get_ident
from unittest.mock import Mock

from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.recovery_cycle import PROFILE, CycleResult, RecoveryCycle
from guardian.recovery_pump import RecoveryPump
from guardian.tests.test_g05_20 import FakeEnvironment, PATH


class PumpTests(unittest.TestCase):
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

    def test_serial_stop_exit(self):
        entered, release = Event(), Event()
        owner = get_ident()
        threads = []

        def tick():
            threads.append(get_ident())
            entered.set()
            if not release.wait(5):
                raise RuntimeError('FIXTURE_TIMEOUT')
            return CycleResult(State.RUNNING, AuthState.READY)

        pump = RecoveryPump(tick)
        self.addCleanup(self.cleanup_pump, pump)
        self.addCleanup(release.set)
        self.assertFalse(pump.pulse())
        self.assertTrue(pump.enable())
        self.assertTrue(pump.pulse())
        self.assertTrue(entered.wait(5))
        self.assertNotEqual(threads[0], owner)
        for _ in range(20):
            self.assertFalse(pump.pulse())
            self.assertIsNone(pump.poll())
        pump.stop()
        self.assertFalse(pump.enable())
        self.assertFalse(pump.close())
        release.set()
        self.assertIsNone(self.collect(pump))
        self.assertFalse(pump.enable())
        self.assertFalse(pump.pulse())
        self.assertTrue(pump.close())
        self.assertFalse(pump.enable())
        self.assertEqual(len(threads), 1)

    def test_worker_failure_latches(self):
        tick = Mock(side_effect=RuntimeError('fixture-private'))
        pump = RecoveryPump(tick)
        self.addCleanup(self.cleanup_pump, pump)
        self.assertTrue(pump.enable())
        self.assertTrue(pump.pulse())
        self.assertIsNone(self.collect(pump))
        self.assertTrue(pump.fault)
        pump.stop()
        self.assertFalse(pump.enable())
        self.assertFalse(pump.pulse())
        tick.assert_called_once()

    def test_persistent_model_cycle(self):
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
        cycle = RecoveryCycle(core, env, store)
        pump = RecoveryPump(lambda: cycle.tick(authorize_submission=True))
        self.addCleanup(self.cleanup_pump, pump)
        self.assertTrue(pump.enable())

        def step(now):
            clock.return_value = now
            self.assertTrue(pump.pulse())
            return self.collect(pump)

        self.assertEqual(step(0).process, State.MISSING_GRACE)
        self.assertEqual(step(1).process, State.STARTING)
        self.assertTrue(step(2).submitted)
        env.observation = Observation.CONNECTED
        self.assertEqual(step(3).auth, AuthState.READY)
        self.assertEqual(step(5).auth, AuthState.READY)
        self.assertEqual((env.starts, env.submits), (1, 1))
        env.target = None
        self.assertEqual(step(10).process, State.MISSING_GRACE)
        self.assertEqual(step(11).process, State.STARTING)
        env.observation = Observation.LOGIN
        self.assertTrue(step(12).submitted)
        env.observation = Observation.CONNECTED
        self.assertEqual(step(13).auth, AuthState.READY)
        self.assertEqual((env.starts, env.submits), (2, 2))
        pump.stop()
        self.assertFalse(pump.pulse())
        self.assertTrue(pump.close())


if __name__ == '__main__':
    unittest.main()
