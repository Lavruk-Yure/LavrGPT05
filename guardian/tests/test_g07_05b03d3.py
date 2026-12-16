"""G07-05B-03D3 TEST_ONLY: повна батьківська сесія, модельні I/O."""

import argparse
import ntpath
import os
import tempfile
import unittest
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from guardian import active_auth_executor as gateway_auth
from guardian import tws_active_recovery as tws_auth
from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.process_identity import IdentityGuard, NativeIdentity
from guardian.process_monitor import ProcessIdentity
from guardian.recovery_cycle import RecoveryCycle
from guardian.recovery_native_session import (
    AUTH_TIMEOUT, GATEWAY, TWS, build_native_pair,
)
from guardian.recovery_permission import RecoveryPermission
from guardian.recovery_worker_context import add_worker_context, worker_context
from guardian.tests.test_g02 import FakeAPI
from guardian.tests.test_g07_05b03c import ModelChild, ModelIO
from guardian.windows_backend import WindowsBackend


class CoexistenceAPI(FakeAPI):
    def __init__(self):
        super().__init__()
        self.links = {}

    def inventory(self, names):
        return [entry for entry in self.items
                if ntpath.basename(entry.executable).casefold() in names]

    def parent_pids(self):
        return dict(self.links)


class CoexistenceIO(ModelIO):
    def __init__(self, name, paths):
        super().__init__(name, paths)
        self.lge_identities = {}
        self.stamps = []
        self.change_on_exchange = False
        self.inventory = CoexistenceAPI()

    def add_lge(self):
        path = self.paths['LGE']
        self.inventory.links.update({10: 8, 11: 10})
        for pid in (10, 11):
            self.lge_identities[pid] = NativeIdentity(pid, path, 2, pid, b'sid')
            self.inventory.items.append(ProcessIdentity(pid, path, 2))

    def read(self, pid):
        if pid in self.lge_identities:
            return self.lge_identities[pid]
        return super().read(pid)

    def reuse_pid(self):
        self.lge_identities[11] = replace(self.lge_identities[11], created=99)

    def launch(self, args, *, cwd, shell):
        if shell or args != [self.paths[self.name]]:
            raise AssertionError('UNEXPECTED_LAUNCH')
        if cwd != str(Path(args[0]).parent) or any(
            entry.pid not in self.lge_identities for entry in self.inventory.items
        ):
            raise AssertionError('UNEXPECTED_CONTEXT')
        self.launches += 1
        pid = 100 + self.launches
        if pid == self.owner.pid:
            pid += 10000
        self.child = ModelChild(args, pid)
        self.target = NativeIdentity(pid, args[0], 2, 100 + self.launches, b'sid')
        self.inventory.items.append(ProcessIdentity(pid, args[0], 2))
        self.observation = Observation.LOGIN
        return self.child

    def lose(self):
        if self.child is None or self.target is None:
            raise AssertionError('MISSING_FIXTURE_CHILD')
        self.child.dead = True
        pid = self.target.pid
        self.inventory.items = [entry for entry in self.inventory.items
                                if entry.pid != pid]
        self.target = None

    def check_context(self, command, kind):
        if self.target is None:
            raise AssertionError('TARGET_ABSENT')
        parser = argparse.ArgumentParser()
        add_worker_context(parser)
        args, _ = parser.parse_known_args(command)
        values = args.test_coexistence
        if not isinstance(values, list):
            raise AssertionError('MISSING_COEXISTENCE')
        guard = IdentityGuard(self, self.name, self.paths[self.name], self.target.pid)
        backend = WindowsBackend([self.paths[self.name]], api=self.inventory,
                                 session_provider=lambda: 2)
        verify = worker_context(args, guard, backend, self)
        if verify is None or verify() != self.target:
            raise AssertionError('WORKER_CONTEXT_INVALID')
        self.stamps.append((kind, tuple(values[-4:])))

    def observe(self, command):
        self.check_context(command, 'observe')
        return super().observe(command)

    def exchange(self, frame, command_factory, deadline):
        if self.change_on_exchange:
            self.reuse_pid()

        def checked(handle):
            command = command_factory(handle)
            self.check_context(command, 'submit')
            return command

        return super().exchange(frame, checked, deadline)


@contextmanager
def session(name, *, lge=True):
    with tempfile.TemporaryDirectory() as tmp, patch.dict(
        os.environ, {'LOCALAPPDATA': tmp},
    ):
        root = Path(tmp)
        paths = {GATEWAY: str(root / 'ibgateway.exe'), TWS: str(root / 'tws.exe'),
                 'LGE': str(root / 'LGE.exe')}
        for path in paths.values():
            Path(path).touch()
        state = (gateway_auth.fence_directory() if name == GATEWAY
                 else tws_auth.fence_path().parent)
        state.mkdir(parents=True)
        AuthFence(state).provision()
        model = CoexistenceIO(name, paths)
        if lge:
            model.add_lge()
        permission = RecoveryPermission()
        lease = permission.enable()
        profile = Profile(name, paths[name], enabled=True, auto_start=True,
                          auto_recover=True, initial_intent=Intent.RUN,
                          missing_grace=1, startup_grace=2, retry_base=1,
                          max_attempts=1, stable_seconds=3)
        profiles = {name: profile}
        with AuthFence(state) as fence, CredentialStore() as store:
            store.put(name, bytearray(b'fixture-user'), bytearray(b'fixture-pass'))
            backend, adapter = build_native_pair(
                name, paths, fence, store, permission, lease,
                api=model.inventory, identity_api=model, session_provider=lambda: 2,
                launcher=model.launch, exchange=model.exchange, runner=model.observe,
                login_ready=model.login_ready, clock=lambda: model.now,
                test_coexistence=True,
            )
            core = Guardian(profiles, IntentStore(state / 'intent.json', profiles),
                            backend, 2, lambda *_a, **_kw: None, lambda: model.now)
            cycle = RecoveryCycle(core, adapter, store, fence=fence, profile=name,
                                  auth_timeout=AUTH_TIMEOUT)

            def step(now):
                model.now = now
                return cycle.tick(authorize_submission=True)

            yield model, permission, fence, step


class CoexistenceSessionTests(unittest.TestCase):
    def test_two_recoveries_and_lge_start_after_ready(self):
        for name in (GATEWAY, TWS):
            with self.subTest(profile=name), session(name, lge=False) as data:
                model, _permission, fence, step = data
                self.assertEqual(step(0).process, State.MISSING_GRACE)
                self.assertEqual(step(1).process, State.STARTING)
                self.assertTrue(step(2).submitted)
                self.assertTrue(fence.pending())
                model.observation = Observation.CONNECTED
                self.assertEqual(step(3).auth, AuthState.READY)
                self.assertFalse(fence.pending())
                model.add_lge()
                self.assertEqual(step(5).auth, AuthState.READY)
                original = dict(model.lge_identities)
                model.lose()
                self.assertEqual(step(10).process, State.MISSING_GRACE)
                self.assertEqual(step(11).process, State.STARTING)
                self.assertTrue(step(12).submitted)
                model.observation = Observation.CONNECTED
                self.assertEqual(step(13).auth, AuthState.READY)
                self.assertFalse(fence.pending())
                self.assertEqual(model.lge_identities, original)
                self.assertEqual((model.launches, model.submissions), (2, 2))
                self.assertEqual([stamp for kind, stamp in model.stamps
                                  if kind == 'submit'],
                                 [('0', '0', '0', '0'), ('10', '10', '11', '11')])
                self.assertIn(('observe', ('10', '10', '11', '11')), model.stamps)
                self.assertTrue(all(not any(frame) for frame in model.frames))

    def test_group_change_at_worker_dispatch_keeps_pending(self):
        for name in (GATEWAY, TWS):
            with self.subTest(profile=name), session(name) as data:
                model, permission, fence, step = data
                step(0)
                self.assertEqual(step(1).process, State.STARTING)
                model.change_on_exchange = True
                self.assertEqual(step(2).auth, AuthState.OPERATOR_REQUIRED)
                self.assertTrue(fence.pending())
                self.assertEqual((model.launches, model.submissions), (1, 0))
                self.assertTrue(all(not any(frame) for frame in model.frames))
                model.lose()
                self.assertEqual(step(20).auth, AuthState.OPERATOR_REQUIRED)
                self.assertIsNone(permission.enable())

    def test_group_change_inside_launch_gate_blocks(self):
        for name in (GATEWAY, TWS):
            with self.subTest(profile=name), session(name) as data:
                model, permission, fence, step = data
                step(0)
                dispatch = permission.dispatch

                def changed(lease, action):
                    model.reuse_pid()
                    return dispatch(lease, action)

                with patch.object(permission, 'dispatch', changed):
                    self.assertEqual(step(1).process, State.BACKOFF)
                self.assertEqual((model.launches, model.submissions), (0, 0))
                self.assertFalse(fence.pending())
                self.assertIsNone(permission.enable())


if __name__ == '__main__':
    unittest.main()
