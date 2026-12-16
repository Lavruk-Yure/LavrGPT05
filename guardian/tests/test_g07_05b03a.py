"""G07-05B-03A TEST_ONLY: AuthFence у постійному worker, без native I/O."""

import tempfile
import time
import unittest
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from pathlib import Path
from threading import Event, get_ident

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.recovery_cycle import PROFILE, CycleResult, RecoveryCycle
from guardian.recovery_pump import RecoveryPump
from guardian.tests.test_g05_20 import PATH, FakeEnvironment
from guardian.tests.test_g06_31e1 import PATH as TWS_PATH
from guardian.tests.test_g06_31e1 import TWS, TwsEnvironment

SessionFactory = Callable[[], AbstractContextManager[Callable[[], CycleResult]]]


def make_session_factory(
    generator: Callable[[], Iterator[Callable[[], CycleResult]]],
) -> SessionFactory:
    # PyCharm не зберігає тип результату contextmanager у цій версії.
    # Локалізуємо хибну діагностику на межі стандартного адаптера.
    # noinspection PyTypeChecker
    return contextmanager(generator)


class WorkerSessionTests(unittest.TestCase):
    def collect(self, pump):
        deadline = time.monotonic() + 5
        while pump.busy and time.monotonic() < deadline:
            result = pump.poll()
            if not pump.busy:
                return result
            time.sleep(0.005)
        self.fail("TICK_TIMEOUT")

    def finish(self, pump, *, success=True):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if pump.close():
                self.assertTrue(success)
                return
            if pump.close_fault:
                self.assertFalse(success)
                return
            time.sleep(0.005)
        self.fail("SESSION_CLOSE_TIMEOUT")

    def assert_fence_locked(self, directory: Path):
        with self.assertRaises(OSError):
            with AuthFence(directory):
                self.fail("FENCE_LOCK_LOST")

    def test_fence_survives_ticks_and_two_recoveries(self):
        for name, path, environment in (
            (PROFILE, PATH, FakeEnvironment),
            (TWS, TWS_PATH, TwsEnvironment),
        ):
            with self.subTest(profile=name), tempfile.TemporaryDirectory() as tmp:
                directory = Path(tmp)
                AuthFence(directory).provision()
                env = environment()
                now = 0
                owner = get_ident()
                lifecycle, pending = [], []
                profile = Profile(
                    name,
                    path,
                    enabled=True,
                    auto_start=True,
                    auto_recover=True,
                    initial_intent=Intent.RUN,
                    missing_grace=1,
                    startup_grace=2,
                    retry_base=1,
                    stable_seconds=3,
                )

                def session() -> Iterator[Callable[[], CycleResult]]:
                    lifecycle.append(("open", get_ident()))
                    with (
                        AuthFence(directory) as worker_fence,
                        CredentialStore() as store,
                    ):
                        store.put(name, bytearray(b"fixture"), bytearray(b"fixture"))
                        profiles = {name: profile}
                        intents = IntentStore(directory / "intent.json", profiles)
                        core = Guardian(
                            profiles,
                            intents,
                            env,
                            2,
                            lambda *_a, **_kw: None,
                            lambda: now,
                        )
                        submit = env.submit

                        def claimed(guard, credentials):
                            worker_fence.claim_submission()
                            return submit(guard, credentials)

                        env.submit = claimed
                        cycle = RecoveryCycle(
                            core,
                            env,
                            store,
                            fence=worker_fence,
                            profile=name,
                        )

                        def tick() -> CycleResult:
                            lifecycle.append(("tick", get_ident()))
                            result = cycle.tick(authorize_submission=True)
                            pending.append(worker_fence.pending())
                            return result

                        yield tick
                    lifecycle.append(("close", get_ident()))

                pump = RecoveryPump(session_factory=make_session_factory(session))
                try:
                    self.assertTrue(pump.enable())

                    def step(value):
                        nonlocal now
                        now = value
                        self.assertTrue(pump.pulse())
                        return self.collect(pump)

                    self.assertEqual(step(0).process, State.MISSING_GRACE)
                    self.assertEqual(step(1).process, State.STARTING)
                    self.assertTrue(step(2).submitted)
                    self.assertTrue(pending[-1])
                    # Інший власник не має права відкрити fence між tick.
                    self.assert_fence_locked(directory)
                    env.observation = Observation.CONNECTED
                    self.assertEqual(step(3).auth, AuthState.READY)
                    self.assertFalse(pending[-1])
                    env.target = None
                    self.assertEqual(step(10).process, State.MISSING_GRACE)
                    self.assertEqual(step(11).process, State.STARTING)
                    env.observation = Observation.LOGIN
                    self.assertTrue(step(12).submitted)
                    self.assertTrue(pending[-1])
                    env.observation = Observation.CONNECTED
                    self.assertEqual(step(13).auth, AuthState.READY)
                    self.assertFalse(pending[-1])
                    self.assertEqual((env.starts, env.submits), (2, 2))
                finally:
                    self.finish(pump)
                with AuthFence(directory) as reopened_fence:
                    self.assertFalse(reopened_fence.pending())
                self.assertEqual([event for event, _ in lifecycle].count("open"), 1)
                self.assertEqual(lifecycle[-1][0], "close")
                self.assertEqual(len({thread for _, thread in lifecycle}), 1)
                self.assertNotEqual(lifecycle[0][1], owner)

    def test_exit_during_pending_drains_then_releases_lock(self):
        entered, release = Event(), Event()
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            AuthFence(directory).provision()

            def session() -> Iterator[Callable[[], CycleResult]]:
                with AuthFence(directory) as worker_fence:

                    def tick() -> CycleResult:
                        worker_fence.arm()
                        worker_fence.claim_submission()
                        entered.set()
                        if not release.wait(5):
                            raise RuntimeError("FIXTURE_TIMEOUT")
                        raise RuntimeError("FIXTURE_UNCERTAIN")

                    yield tick

            pump = RecoveryPump(session_factory=make_session_factory(session))
            try:
                self.assertTrue(pump.enable())
                self.assertTrue(pump.pulse())
                self.assertTrue(entered.wait(5))
                self.assertFalse(pump.close())
                self.assertFalse(pump.pulse())
                self.assert_fence_locked(directory)
            finally:
                release.set()
                self.finish(pump)
            self.assertTrue(pump.fault)
            with AuthFence(directory) as reopened_fence:
                self.assertTrue(reopened_fence.pending())

    def test_cleanup_failure_not_reported_as_closed(self):
        def session() -> Iterator[Callable[[], CycleResult]]:
            yield lambda: CycleResult(State.RUNNING, AuthState.READY)
            raise RuntimeError("FIXTURE_CLOSE_FAILURE")

        pump = RecoveryPump(session_factory=make_session_factory(session))
        try:
            self.assertTrue(pump.enable())
            self.assertTrue(pump.pulse())
            self.assertEqual(self.collect(pump).auth, AuthState.READY)
        finally:
            self.finish(pump, success=False)
        self.assertTrue(pump.close_fault)
        self.assertTrue(pump.fault)
        self.assertFalse(pump.close())
        self.assertFalse(pump.enable())


if __name__ == "__main__":
    unittest.main()
