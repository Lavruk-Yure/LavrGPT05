"""G07-05B-03C TEST_ONLY: реальні класи recovery, лише модельні I/O."""

import io
import os
import sys
import tempfile
import time
import unittest
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event
from unittest.mock import patch

from guardian import active_auth_executor as gateway_auth
from guardian import tws_active_recovery as tws_auth
from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.process_identity import NativeIdentity
from guardian.process_monitor import ProcessIdentity
from guardian.recovery_cycle import CycleResult, RecoveryCycle
from guardian.recovery_native_session import (
    AUTH_TIMEOUT, GATEWAY, TWS, build_native_pair,
)
from guardian.recovery_permission import RecoveryPermission
from guardian.recovery_pump import RecoveryPump
from guardian.tests.test_g02 import FakeAPI, FakeChild
from guardian.tests.test_g07_05b03a import make_session_factory
from guardian.worker_ipc import wipe


class ModelChild(FakeChild):
    def __init__(self, args, pid):
        super().__init__(args)
        self.pid = pid


class ModelIO:
    def __init__(self, name, paths):
        self.name = name
        self.paths = paths
        self.inventory = FakeAPI()
        self.owner = NativeIdentity(os.getpid(), sys.executable, 2, 1, b'sid')
        self.target: NativeIdentity | None = None
        self.child: ModelChild | None = None
        self.launches = 0
        self.submissions = 0
        self.frames = []
        self.observation = Observation.LOGIN
        self.login_visible = True
        self.entered = Event()
        self.release = Event()
        self.pause_observer = False
        self.worker_result = 0
        self.now = 0

    def read(self, pid):
        if pid == self.owner.pid:
            return self.owner
        if self.target is None or self.target.pid != pid:
            raise OSError('FIXTURE_PROCESS_ABSENT')
        return self.target

    def launch(self, args, *, cwd, shell):
        if shell or args != [self.paths[self.name]]:
            raise AssertionError('UNEXPECTED_LAUNCH')
        if cwd != str(Path(args[0]).parent) or self.inventory.items:
            raise AssertionError('UNEXPECTED_CONTEXT')
        self.launches += 1
        pid = 100 + self.launches
        if pid == self.owner.pid:
            pid += 10000
        self.child = ModelChild(args, pid)
        self.target = NativeIdentity(pid, args[0], 2, 10 + self.launches, b'sid')
        self.inventory.items = [ProcessIdentity(pid, args[0], 2)]
        self.observation = Observation.LOGIN
        return self.child

    def lose(self):
        if self.child is None:
            raise AssertionError('MISSING_FIXTURE_CHILD')
        self.child.dead = True
        self.target = None
        self.inventory.items.clear()

    def login_ready(self, pid):
        if self.target is None or pid != self.target.pid:
            raise AssertionError('UNEXPECTED_PID')
        return self.login_visible

    def observe(self, command):
        module = ('guardian.native_recovery' if self.name == GATEWAY
                  else 'guardian.tws_native_recovery')
        if (self.target is None or module not in command
                or str(self.target.pid) not in command):
            raise AssertionError('WRONG_OBSERVER')
        if self.pause_observer:
            self.entered.set()
            if not self.release.wait(5):
                raise RuntimeError('FIXTURE_TIMEOUT')
        return self.observation

    def exchange(self, frame, command_factory, deadline):
        self.frames.append(frame)
        try:
            command = command_factory(123)
            module = ('guardian.active_auth_executor' if self.name == GATEWAY
                      else 'guardian.tws_active_recovery')
            if not any(module in value for value in command):
                raise AssertionError('WRONG_WORKER')
            if 'fixture-user' in str(command) or 'fixture-pass' in str(command):
                raise AssertionError('SECRET_IN_ARGV')
            flag = tws_auth.TEST_SUBMIT_DEADLINE_FLAG
            extended_tws = self.name == TWS and '--test-coexistence' in command
            if extended_tws:
                if flag not in command or float(command[command.index(flag) + 1]) != (
                    self.now + tws_auth.TIMEOUT
                ):
                    raise AssertionError('WRONG_SUBMIT_DEADLINE')
                timeout = tws_auth.TEST_WORKER_TIMEOUT
            else:
                if flag in command:
                    raise AssertionError('UNEXPECTED_SUBMIT_DEADLINE')
                timeout = (gateway_auth.TIMEOUT if self.name == GATEWAY
                           else tws_auth.TIMEOUT)
            if deadline != self.now + timeout:
                raise AssertionError('WRONG_DEADLINE')
            with CredentialStore() as received:
                decoder = (gateway_auth.receive_active if self.name == GATEWAY
                           else tws_auth.receive_frame)
                decoder(io.BytesIO(frame), received)
                with received.borrow(self.name) as (user, password):
                    if user != b'fixture-user' or password != b'fixture-pass':
                        raise AssertionError('IPC_PROTOCOL_MISMATCH')
            self.submissions += 1
            return self.worker_result
        finally:
            wipe(frame)


class NativeSessionTests(unittest.TestCase):
    def setup_model(self, name, directory):
        paths = {GATEWAY: str(directory / 'ibgateway.exe'),
                 TWS: str(directory / 'tws.exe'), 'LGE': str(directory / 'LGE.exe')}
        for path in paths.values():
            Path(path).touch()
        state = (gateway_auth.fence_directory() if name == GATEWAY
                 else tws_auth.fence_path().parent)
        state.mkdir(parents=True, exist_ok=False)
        AuthFence(state).provision()
        model = ModelIO(name, paths)
        permission = RecoveryPermission()
        lease = permission.enable()
        profile = Profile(name, paths[name], enabled=True, auto_start=True,
                          auto_recover=True, initial_intent=Intent.RUN,
                          missing_grace=1, startup_grace=2, retry_base=1,
                          max_attempts=1, stable_seconds=3)
        profiles = {name: profile}

        def session() -> Iterator[Callable[[], CycleResult]]:
            with AuthFence(state) as fence, CredentialStore() as store:
                store.put(name, bytearray(b'fixture-user'), bytearray(b'fixture-pass'))
                backend, adapter = build_native_pair(
                    name, paths, fence, store, permission, lease,
                    api=model.inventory, identity_api=model,
                    session_provider=lambda: 2, launcher=model.launch,
                    exchange=model.exchange, runner=model.observe,
                    login_ready=model.login_ready, clock=lambda: model.now,
                )
                core = Guardian(profiles, IntentStore(state / 'intent.json', profiles),
                                backend, 2, lambda *_a, **_kw: None, lambda: model.now)
                cycle = RecoveryCycle(core, adapter, store, fence=fence, profile=name,
                                      auth_timeout=AUTH_TIMEOUT)
                yield lambda: cycle.tick(authorize_submission=True)

        pump = RecoveryPump(session_factory=make_session_factory(session))
        self.assertTrue(pump.enable())
        return model, permission, pump, state

    def step(self, model, pump, now):
        model.now = now
        self.assertTrue(pump.pulse())
        deadline = time.monotonic() + 5
        while pump.busy and time.monotonic() < deadline:
            result = pump.poll()
            if not pump.busy:
                self.assertIsNotNone(result)
                return result
            time.sleep(0.005)
        self.fail('TICK_TIMEOUT')

    def finish(self, pump, permission):
        permission.stop()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if pump.close():
                self.assertFalse(pump.close_fault)
                return
            time.sleep(0.005)
        self.fail('CLOSE_TIMEOUT')

    def test_two_recoveries_native_protocols(self):
        for name in (GATEWAY, TWS):
            with self.subTest(profile=name), tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {'LOCALAPPDATA': tmp}):
                    model, permission, pump, state = self.setup_model(name, Path(tmp))
                    try:
                        for start in (0, 10):
                            self.assertEqual(self.step(model, pump, start).process,
                                             State.MISSING_GRACE)
                            self.assertEqual(self.step(model, pump, start + 1).process,
                                             State.STARTING)
                            model.login_visible = False
                            self.assertEqual(self.step(model, pump, start + 2).auth,
                                             AuthState.STARTING)
                            model.login_visible = True
                            self.assertTrue(self.step(model, pump, start + 3).submitted)
                            model.observation = Observation.CONNECTED
                            self.assertEqual(self.step(model, pump, start + 4).auth,
                                             AuthState.READY)
                            self.assertEqual(self.step(model, pump, start + 6).auth,
                                             AuthState.READY)
                            model.lose()
                        self.assertEqual((model.launches, model.submissions), (2, 2))
                        self.assertTrue(all(not any(frame) for frame in model.frames))
                    finally:
                        self.finish(pump, permission)
                    with AuthFence(state) as reopened:
                        self.assertFalse(reopened.pending())

    def test_stop_during_native_observation_keeps_pending(self):
        for name in (GATEWAY, TWS):
            with self.subTest(profile=name), tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {'LOCALAPPDATA': tmp}):
                    model, permission, pump, state = self.setup_model(name, Path(tmp))
                    try:
                        self.step(model, pump, 0)
                        self.step(model, pump, 1)
                        model.pause_observer = True
                        model.now = 2
                        self.assertTrue(pump.pulse())
                        self.assertTrue(model.entered.wait(5))
                        permission.stop()
                        pump.stop()
                    finally:
                        model.release.set()
                        self.finish(pump, permission)
                    self.assertEqual(model.launches, 1)
                    self.assertEqual(model.submissions, 0)
                    with AuthFence(state) as reopened:
                        self.assertTrue(reopened.pending())

    def test_uncertain_worker_blocks_next_launch(self):
        for name in (GATEWAY, TWS):
            with self.subTest(profile=name), tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {'LOCALAPPDATA': tmp}):
                    model, permission, pump, state = self.setup_model(name, Path(tmp))
                    try:
                        self.step(model, pump, 0)
                        self.step(model, pump, 1)
                        model.worker_result = 2
                        self.assertEqual(self.step(model, pump, 2).auth,
                                         AuthState.OPERATOR_REQUIRED)
                        model.lose()
                        self.assertEqual(self.step(model, pump, 20).auth,
                                         AuthState.OPERATOR_REQUIRED)
                        self.assertEqual((model.launches, model.submissions), (1, 1))
                        self.assertTrue(all(not any(frame) for frame in model.frames))
                    finally:
                        self.finish(pump, permission)
                    self.assertIsNone(permission.enable())
                    with AuthFence(state) as reopened:
                        self.assertTrue(reopened.pending())

    def test_lge_present_denies_launch(self):
        for name in (GATEWAY, TWS):
            with self.subTest(profile=name), tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {'LOCALAPPDATA': tmp}):
                    model, permission, pump, state = self.setup_model(name, Path(tmp))
                    try:
                        self.step(model, pump, 0)
                        scans = 0
                        original = model.inventory.inventory

                        def appeared(names):
                            nonlocal scans
                            scans += 1
                            if scans >= 3:
                                model.inventory.items = [ProcessIdentity(
                                    55, model.paths['LGE'], 2,
                                )]
                            return original(names)

                        # LGE з'являється після первинної перевірки isolation.
                        with patch.object(model.inventory, 'inventory', appeared):
                            self.assertEqual(self.step(model, pump, 1).process,
                                             State.BACKOFF)
                        self.assertGreaterEqual(scans, 4)
                        self.assertEqual((model.launches, model.submissions), (0, 0))
                    finally:
                        self.finish(pump, permission)
                    with AuthFence(state) as reopened:
                        self.assertFalse(reopened.pending())


if __name__ == '__main__':
    unittest.main()
