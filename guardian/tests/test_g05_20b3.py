"""Контракти одноразового recovery; без запуску Gateway."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.process_identity import NativeIdentity
from guardian.recovery_cycle import PROFILE, CycleResult, RecoveryCycle
from guardian.recovery_smoke import (
    ActiveRecoveryAdapter,
    SingleLaunchBackend,
    monitor,
    wait_for_loss,
)
from guardian.tests.test_g05_20 import PATH, FakeEnvironment


class LaunchTests(unittest.TestCase):
    def setUp(self):
        with patch(
            "guardian.recovery_smoke.WindowsBackend.__init__", return_value=None
        ):
            self.backend = SingleLaunchBackend("dummy", Mock(), Mock())
        self.backend.fence.pending.return_value = False
        self.backend.lge.snapshot.return_value = []
        self.backend.snapshot = Mock(return_value=[])
        self.backend.api = Mock()
        self.backend.api.listener_pids.return_value = set()
        self.launch = patch("guardian.recovery_smoke.WindowsBackend.start")
        self.start = self.launch.start()
        self.addCleanup(self.launch.stop)

    def test_not_armed(self):
        with self.assertRaises(RuntimeError):
            self.backend.start("dummy")
        self.start.assert_not_called()

    def test_only_one_launch(self):
        self.backend.armed = True
        self.backend.start("dummy")
        with self.assertRaises(RuntimeError):
            self.backend.start("dummy")
        self.start.assert_called_once_with("dummy")

    def test_failure_does_not_retry(self):
        self.backend.armed = True
        self.start.side_effect = OSError("launch")
        with self.assertRaises(OSError):
            self.backend.start("dummy")
        with self.assertRaises(RuntimeError):
            self.backend.start("dummy")
        self.start.assert_called_once()

    def test_pending_blocks(self):
        self.backend.armed = True
        self.backend.fence.pending.return_value = True
        with self.assertRaises(RuntimeError):
            self.backend.start("dummy")
        self.start.assert_not_called()

    def test_lge_blocks(self):
        self.backend.armed = True
        self.backend.lge.snapshot.return_value = [object()]
        with self.assertRaises(RuntimeError):
            self.backend.start("dummy")
        self.start.assert_not_called()

    def test_port_blocks(self):
        self.backend.armed = True
        self.backend.api.listener_pids.return_value = {1}
        with self.assertRaises(RuntimeError):
            self.backend.start("dummy")
        self.start.assert_not_called()


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock(launch_count=1)
        self.fence = Mock()
        self.fence.pending.return_value = True
        self.guard = Mock()
        self.store = Mock()
        with patch("guardian.recovery_smoke.NativeRecoveryAdapter") as base:
            base.return_value.launched_here.return_value = True
            self.adapter = ActiveRecoveryAdapter(
                self.backend, "gateway", self.fence, Mock(), "lge"
            )

    def test_external_process_blocks_submit(self):
        self.adapter.base.launched_here.return_value = False
        with self.assertRaises(RuntimeError):
            self.adapter.submit(self.guard, self.store)
        self.assertEqual(self.adapter.submit_count, 0)

    def test_fence_required(self):
        self.fence.pending.return_value = False
        with self.assertRaises(RuntimeError):
            self.adapter.submit(self.guard, self.store)
        self.assertEqual(self.adapter.submit_count, 0)

    def test_one_exchange(self):
        with (
            patch("guardian.recovery_smoke.check_isolation"),
            patch(
                "guardian.recovery_smoke.port_snapshot",
                return_value=("NOT_LISTENING", "NOT_LISTENING"),
            ),
            patch(
                "guardian.recovery_smoke.make_active_frame",
                return_value=bytearray(b"dummy"),
            ),
            patch("guardian.recovery_smoke.exchange_active", return_value=0) as ex,
        ):
            self.assertTrue(self.adapter.submit(self.guard, self.store))
            with self.assertRaises(RuntimeError):
                self.adapter.submit(self.guard, self.store)
            ex.assert_called_once()
        self.fence.arm.assert_not_called()
        self.fence.resolve_ready.assert_not_called()

    def test_starting_without_form(self):
        with (
            patch("guardian.recovery_smoke.check_isolation"),
            patch("guardian.recovery_smoke.os.getpid", return_value=42),
            patch(
                "guardian.recovery_smoke.port_snapshot",
                return_value=("NOT_LISTENING", "NOT_LISTENING"),
            ),
            patch("guardian.recovery_smoke.login_window", side_effect=RuntimeError),
            patch("guardian.recovery_smoke.run_worker") as worker,
        ):
            self.guard.owner_pid = 42
            self.assertEqual(self.adapter.observe(self.guard), Observation.STARTING)
            worker.assert_not_called()


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.old = SimpleNamespace(pid=10, created=1)
        self.new = SimpleNamespace(pid=11, created=2)
        self.backend = Mock(launch_count=1)
        self.adapter = Mock(submit_count=1)
        self.adapter.lge.snapshot.return_value = []
        self.adapter.launched_here.return_value = True
        self.adapter.fence.pending.return_value = False
        self.cycle = Mock(guard=SimpleNamespace(target=self.new))
        self.cycle.tick.return_value = CycleResult(State.RUNNING, AuthState.READY)

    def clock(self):
        return self.now

    def pause(self, seconds):
        self.now += seconds

    def run_monitor(self):
        return monitor(
            self.cycle,
            self.backend,
            self.adapter,
            self.old,
            clock=self.clock,
            pause=self.pause,
            timeout=4,
        )

    def test_ready_twice(self):
        self.assertEqual(self.run_monitor(), 11)
        self.assertEqual(self.cycle.tick.call_count, 2)

    def test_no_submit_cannot_pass(self):
        self.adapter.submit_count = 0
        with self.assertRaisesRegex(RuntimeError, "RECOVERY_PROOF_MISSING"):
            self.run_monitor()

    def test_pending_cannot_pass(self):
        self.adapter.fence.pending.return_value = True
        with self.assertRaisesRegex(RuntimeError, "RECOVERY_PROOF_MISSING"):
            self.run_monitor()

    def test_old_identity_cannot_pass(self):
        self.cycle.guard.target = self.old
        with self.assertRaisesRegex(RuntimeError, "RECOVERY_PROOF_MISSING"):
            self.run_monitor()

    def test_operator_required_stops(self):
        self.cycle.tick.return_value = CycleResult(None, AuthState.OPERATOR_REQUIRED)
        with self.assertRaisesRegex(RuntimeError, "RECOVERY_BLOCKED"):
            self.run_monitor()
        self.cycle.tick.assert_called_once()

    def test_disconnect_only_times_out(self):
        self.cycle.tick.return_value = CycleResult(State.RUNNING, AuthState.WAIT_BROKER)
        with self.assertRaisesRegex(RuntimeError, "RECOVERY_TIMEOUT"):
            self.run_monitor()
        self.backend.start.assert_not_called()

    def test_wait_for_loss(self):
        initial = Mock(target=self.old)
        self.backend.snapshot.side_effect = [[self.old], []]
        wait_for_loss(
            self.backend, self.adapter, initial, clock=self.clock, pause=self.pause
        )
        initial.verify.assert_called_once()
        self.backend.start.assert_not_called()

    def test_replacement_before_loss_blocks(self):
        initial = Mock(target=self.old)
        self.backend.snapshot.return_value = [self.new]
        with self.assertRaisesRegex(RuntimeError, "TARGET_CHANGED"):
            wait_for_loss(
                self.backend, self.adapter, initial, clock=self.clock, pause=self.pause
            )
        self.backend.start.assert_not_called()


class EndToEndTests(unittest.TestCase):
    def test_cycle_fence_and_recovered_identity(self):
        env = FakeEnvironment()
        env.target = NativeIdentity(41, PATH, 2, 1, b"owner")
        old = env.target
        env.observation = Observation.CONNECTED
        now = [0]

        def clock():
            return now[0]

        def pause(seconds):
            now[0] += seconds
            if env.starts:
                env.observation = (
                    Observation.CONNECTED if env.submits else Observation.LOGIN
                )

        profile = Profile(
            PROFILE,
            PATH,
            enabled=True,
            auto_recover=True,
            initial_intent=Intent.RUN,
            missing_grace=1,
        )
        profiles = {PROFILE: profile}
        with tempfile.TemporaryDirectory() as folder:
            directory = Path(folder)
            fence = AuthFence(directory)
            fence.provision()
            with fence, CredentialStore() as credentials:
                credentials.put(PROFILE, bytearray(b"fake"), bytearray(b"fake"))
                core = Guardian(
                    profiles,
                    IntentStore(directory / "intent.json", profiles),
                    env,
                    2,
                    lambda *_a, **_kw: None,
                    clock,
                )
                # Реальні RecoveryCycle, AuthFence та CredentialStore;
                # лише Windows/JAB замінено моделлю.
                adapter = Mock(wraps=env, fence=fence, lge=Mock())
                adapter.lge.snapshot.return_value = []
                backend = SimpleNamespace(launch_count=0)

                def tick(**kwargs):
                    result = cycle.tick(**kwargs)
                    backend.launch_count = env.starts
                    adapter.submit_count = env.submits
                    return result

                # noinspection PyTypeChecker
                cycle = RecoveryCycle(core, adapter, credentials, fence=fence)
                self.assertEqual(cycle.tick().auth, AuthState.READY)
                env.target = None
                wrapped = Mock()
                wrapped.tick.side_effect = tick

                def submit(guard, store):
                    self.assertTrue(fence.pending())
                    result = env.submit(guard, store)
                    return result

                adapter.submit.side_effect = submit

                def observe(guard):
                    wrapped.guard = cycle.guard
                    return env.observe(guard)

                adapter.observe.side_effect = observe
                pid = monitor(
                    wrapped, backend, adapter, old, clock=clock, pause=pause, timeout=10
                )
                self.assertEqual(pid, 42)
                self.assertEqual((env.starts, env.submits), (1, 1))
                self.assertFalse(fence.pending())


if __name__ == "__main__":
    unittest.main()
