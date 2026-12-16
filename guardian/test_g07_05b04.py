"""G07-05B-04 TEST_ONLY: GUI lifecycle; реальні класи, модельні I/O."""

import importlib.util
import os
from pathlib import Path
from threading import Event
import tempfile
import time
import unittest
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from unittest.mock import patch

from guardian import active_auth_executor as gateway_auth
from guardian import tws_active_recovery as tws_auth
from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.gui_recovery import GuiRecovery, RecoveryFactory
from guardian.gui_session import GuiSession
from guardian.recovery_cycle import CycleResult, RecoveryCycle
from guardian.recovery_native_session import (
    AUTH_TIMEOUT, GATEWAY, TWS, build_native_pair,
)
from guardian.recovery_permission import ActionDenied, RecoveryPermission
from guardian.tests.test_g07_05b03d3 import CoexistenceIO

# Ліміт лише для тесту: Windows I/O та планування робочого потоку.
MODEL_WAIT = 30

PATHS = {GATEWAY: r'C:\Fixture\ibgateway.exe', TWS: r'C:\Fixture\tws.exe',
         'LGE': r'C:\Fixture\LGE.exe'}


def make_recovery_factory(generator: Callable[
    [str, dict[str, str | None], CredentialStore, RecoveryPermission, object],
    Iterator[Callable[[], CycleResult]],
]) -> RecoveryFactory:
    # PyCharm втрачає тип contextmanager; контракт збережено на межі адаптера.
    # noinspection PyTypeChecker
    return contextmanager(generator)


def credentials(session, profile):
    session.put(profile, bytearray(b'fixture-user'), bytearray(b'fixture-pass'))


def until(predicate, advance, seconds=5):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        advance()
        if predicate():
            return True
        time.sleep(0.005)
    return False


class GuiRecoveryTests(unittest.TestCase):
    def finish(self, recovery, seconds=5):
        recovery.begin_exit()
        self.assertTrue(until(lambda: recovery.exit_ready, recovery.advance,
                              seconds=seconds), 'EXIT_NOT_READY')
        recovery.session.close()

    def wait_model_ready(self, recovery, name, model, stage, history):
        started = time.monotonic()
        # Не чекаємо весь ліміт після незворотного блокування.
        until(lambda: recovery.status(name) == 'RUNNING / READY'
              or recovery.blocked, recovery.advance, seconds=MODEL_WAIT)
        elapsed = time.monotonic() - started
        status = recovery.status(name)
        details = (f'{name}; {stage}; STATUS={status}; '
                   f'ELAPSED={elapsed:.3f}s; TICKS={model.now}; '
                   f'LAUNCHES={model.launches}; SUBMITS={model.submissions}; '
                   f'BLOCKED={recovery.blocked}; HISTORY={list(history.copy())}')
        self.assertEqual(status, 'RUNNING / READY', details)
        print(f'MODEL_READY; {name}; {stage}; ELAPSED={elapsed:.3f}s', flush=True)

    def test_native_model_run_stop_and_restart(self):
        for name in (GATEWAY, TWS):
            with self.subTest(profile=name), tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {'LOCALAPPDATA': tmp}):
                    self.check_model(name, Path(tmp))

    def check_model(self, name, root):
        paths = {profile: str(root / Path(path.replace('\\', '/')).name)
                 for profile, path in PATHS.items()}
        for path in paths.values():
            Path(path).touch()
        directory = (gateway_auth.fence_directory() if name == GATEWAY
                     else tws_auth.fence_path().parent)
        directory.mkdir(parents=True)
        AuthFence(directory).provision()
        model = CoexistenceIO(name, paths)
        model.add_lge()
        history = deque(maxlen=12)
        session = GuiSession()
        credentials(session, name)

        @make_recovery_factory
        def factory(profile, snapshot, store, permission, lease):
            self.assertEqual(profile, name)
            self.assertEqual(snapshot, paths)
            with AuthFence(directory) as fence:
                backend, adapter = build_native_pair(
                    name, snapshot, fence, store, permission, lease,
                    api=model.inventory, identity_api=model,
                    session_provider=lambda: 2, launcher=model.launch,
                    exchange=model.exchange, runner=model.observe,
                    login_ready=model.login_ready, clock=lambda: model.now,
                    test_coexistence=True,
                )
                profiles = {name: Profile(
                    name, paths[name], enabled=True, auto_start=True,
                    auto_recover=True, initial_intent=Intent.RUN,
                    missing_grace=1, startup_grace=2, retry_base=1,
                )}
                core = Guardian(
                    profiles, IntentStore(directory / 'intent.json', profiles),
                    backend, 2, lambda *_a, **_kw: None, lambda: model.now,
                )
                cycle = RecoveryCycle(core, adapter, store, fence=fence,
                                      profile=name, auth_timeout=AUTH_TIMEOUT)

                def tick():
                    model.now += 1
                    result = cycle.tick(authorize_submission=True)
                    process = result.process.value if result.process else '-'
                    history.append(f'{model.now}:{process}/{result.auth.value}')
                    if result.submitted:
                        model.observation = Observation.CONNECTED
                    return result

                yield tick

        recovery = GuiRecovery(session, factory)
        try:
            recovery.run(name, paths)
            self.wait_model_ready(recovery, name, model, 'FIRST_RUN', history)
            self.assertEqual((model.launches, model.submissions), (1, 1))
            recovery.stop(name)
            self.assertFalse(session.has_credentials(name))
            self.assertFalse(recovery.can_run)
            self.assertTrue(until(lambda: recovery.can_run, recovery.advance,
                                  seconds=MODEL_WAIT), 'STOP_DRAIN_NOT_READY')
            self.assertEqual(recovery.status(name), 'STOP')
            self.assertIsNone(recovery.worker_store)
            with AuthFence(directory) as reopened:
                self.assertFalse(reopened.pending())
            # Новий RUN має новий lease і новий worker; наявний READY не Submit.
            credentials(session, name)
            recovery.run(name, paths)
            self.wait_model_ready(recovery, name, model, 'SECOND_RUN', history)
            self.assertEqual((model.launches, model.submissions), (1, 1))
        finally:
            self.finish(recovery, seconds=MODEL_WAIT)

    def test_stop_revokes_before_drain_and_discards_result(self):
        entered, release = Event(), Event()
        stores, actions = [], []
        session = GuiSession()
        credentials(session, GATEWAY)

        @make_recovery_factory
        def factory(profile, _paths, store, permission, lease):
            stores.append(store)

            def tick():
                with store.borrow(profile):
                    entered.set()
                    if not release.wait(5):
                        raise RuntimeError('FIXTURE_TIMEOUT')
                    with self.assertRaises(ActionDenied):
                        permission.dispatch(lease, lambda: actions.append(1))
                return CycleResult(State.RUNNING, AuthState.READY)

            yield tick

        recovery = GuiRecovery(session, factory)
        try:
            recovery.run(GATEWAY, PATHS)
            recovery.advance()
            self.assertTrue(entered.wait(5))
            recovery.stop(GATEWAY)
            self.assertFalse(session.has_credentials(GATEWAY))
            self.assertEqual(recovery.status(GATEWAY), 'DRAINING')
            credentials(session, TWS)
            with self.assertRaises(ValueError):
                recovery.run(TWS, PATHS)
            recovery.begin_exit()
            self.assertFalse(recovery.exit_ready)
            release.set()
            self.assertTrue(until(lambda: recovery.exit_ready, recovery.advance))
            self.assertEqual(actions, [])
            self.assertEqual(recovery.status(GATEWAY), 'STOP')
            self.assertFalse(stores[0].has_credentials(GATEWAY))
            self.assertFalse(session.has_credentials(TWS))
        finally:
            release.set()
            self.finish(recovery)

    def test_operator_required_latches_across_run(self):
        session = GuiSession()
        credentials(session, TWS)

        @make_recovery_factory
        def factory(_profile, _paths, _store, _permission, _lease):
            yield lambda: CycleResult(None, AuthState.OPERATOR_REQUIRED)

        recovery = GuiRecovery(session, factory)
        try:
            recovery.run(TWS, PATHS)
            self.assertTrue(until(lambda: recovery.pump is None, recovery.advance))
            self.assertEqual(recovery.status(TWS), 'OPERATOR_REQUIRED')
            self.assertFalse(session.has_credentials(TWS))
            credentials(session, GATEWAY)
            with self.assertRaises(ValueError):
                recovery.run(GATEWAY, PATHS)
        finally:
            self.finish(recovery)


@unittest.skipUnless(importlib.util.find_spec('PySide6'), 'PySide6 required')
class GuiWindowTests(unittest.TestCase):
    def test_qt_timer_hidden_window_and_exit(self):
        os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')
        from PySide6.QtWidgets import QApplication
        from guardian.guardian_gui import GuardianWindow

        app = QApplication.instance() or QApplication([])
        entered, release = Event(), Event()
        calls = []

        @make_recovery_factory
        def factory(_profile, _paths, _store, _permission, _lease):
            def tick():
                calls.append(1)
                entered.set()
                if not release.wait(5):
                    raise RuntimeError('FIXTURE_TIMEOUT')
                return CycleResult(State.RUNNING, AuthState.READY)

            yield tick

        with tempfile.TemporaryDirectory() as tmp:
            window = GuardianWindow(
                PATHS, 'TEST_ONLY', 4002, lambda _paths: None,
                lambda *_args: [], Path(tmp) / 'fixture.conf',
                test_recovery_factory=factory,
            )
            recovery = window.recovery
            if recovery is None:
                raise AssertionError('RECOVERY_NOT_INTEGRATED')
            try:
                window.show()
                window.table.selectRow(0)
                credentials(window.session, GATEWAY)
                window.update_view()
                window.run_button.click()
                self.assertEqual(window.session.intents[GATEWAY], Intent.RUN)
                window.hide()  # Імітація прихованого вікна в System Tray.
                self.assertTrue(until(entered.is_set, app.processEvents))
                self.assertFalse(window.run_button.isEnabled())
                window.exit_guardian()
                self.assertFalse(recovery.exit_ready)
                self.assertTrue(window.recovery_timer.isActive())
                self.assertFalse(window.session.has_credentials(GATEWAY))
                release.set()
                self.assertTrue(until(lambda: not window.recovery_timer.isActive(),
                                      app.processEvents))
                self.assertTrue(recovery.exit_ready)
                self.assertEqual(calls, [1])
            finally:
                release.set()
                recovery.begin_exit()
                self.assertTrue(until(lambda: recovery.exit_ready, recovery.advance))
                window.close()
                app.processEvents()


if __name__ == '__main__':
    unittest.main()
