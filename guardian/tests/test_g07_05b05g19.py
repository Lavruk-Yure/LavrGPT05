"""G07-05B-05G-19 TEST_ONLY: тихий TWS після підтвердженого READY."""

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import contextmanager, redirect_stdout
from pathlib import Path
from typing import Callable, cast
from unittest.mock import Mock, patch

from guardian import native_recovery as native
from guardian import paper_gui_acceptance as acceptance
from guardian import tws_native_recovery as tws
from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthMachine, AuthState, Observation
from guardian.guardian_core import State
from guardian.guardian_credentials import CredentialStore
from guardian.recovery_cycle import CycleResult
from guardian.recovery_native_session import GATEWAY, TWS
from guardian.recovery_permission import RecoveryPermission
from guardian.tests.test_g06_30b10 import FakeJAB
from guardian.tests.test_g07_05b03d2 import Fixture
from guardian.tests.test_g07_05b03d3 import CoexistenceIO
from guardian.tests.test_g07_05b05a import setup_paths
from guardian.tests.test_g07_05b05g11 import BASE, COMMAND, GATEWAY as GATEWAY_CMD


class QuietObservationTests(unittest.TestCase):
    def check(self, api):
        try:
            return tws.observe_paper_ui(api, api.verify)
        finally:
            self.assertEqual(api.clicks, [])
            self.assertEqual(api.outstanding, 0)

    def test_main_is_only_paper_ui_not_primary(self):
        for primary in ('connected', 'disconnected', 'unknown'):
            with self.subTest(primary=primary):
                self.assertEqual(self.check(FakeJAB(primary)),
                                 Observation.PAPER_UI_AUTHENTICATED)

    def test_login_duplicate_and_existing_dialog_remain_unknown(self):
        dialog = FakeJAB()
        dialog.windows = frozenset({1, 2})
        for api in (FakeJAB(login=True), FakeJAB(duplicate=True), dialog):
            with self.subTest(api=api):
                self.assertEqual(self.check(api), Observation.UNKNOWN)

    def test_recheck_window_context_before_reporting(self):
        api = FakeJAB()
        verify = api.verify

        def changed(expected=None):
            if expected is not None:
                api.windows = frozenset({1, 2})
            return verify(expected)

        with patch.object(api, 'verify', changed):
            with self.assertRaisesRegex(RuntimeError, 'WINDOW_CONTEXT_CHANGED'):
                self.check(api)

    def test_ui_status_cannot_authorize_or_resolve_login(self):
        machine = AuthMachine()
        for now in (0, 1):
            decision = machine.step(
                Observation.PAPER_UI_AUTHENTICATED, now=now, run=True,
                credentials_present=True, authorize_submission=True,
            )
            self.assertEqual(decision.state, AuthState.UNKNOWN)
            self.assertFalse(decision.submit_once)


class QuietWorkerTests(unittest.TestCase):
    def test_worker_selects_quiet_observer_and_requires_context(self):
        for context in (True, False):
            with self.subTest(context=context):
                model = Fixture(TWS, present=False)
                args = model.args()
                args.test_quiet_paper_ui = True
                if not context:
                    args.test_coexistence = None
                api = FakeJAB()
                with (
                    patch.object(tws, 'WindowsIdentityAPI',
                                 return_value=model.identity),
                    patch.object(tws, 'WindowsBackend', model.backend),
                    patch.object(tws, 'target_windows', return_value=(1,)),
                    patch.object(tws, 'PaperJAB', return_value=api) as bridge,
                    patch.object(tws, 'observe_window') as full_probe,
                    patch.object(os, 'getppid', return_value=1),
                    patch.object(os, 'getpid', return_value=2),
                ):
                    if context:
                        self.assertEqual(tws.worker(args),
                                         Observation.PAPER_UI_AUTHENTICATED)
                        bridge.assert_called_once()
                    else:
                        with self.assertRaisesRegex(
                            RuntimeError, 'COEXISTENCE_CONTEXT_REQUIRED',
                        ):
                            tws.worker(args)
                        bridge.assert_not_called()
                    full_probe.assert_not_called()
                self.assertEqual(api.clicks, [])
                self.assertEqual(api.outstanding, 0)

    def test_worker_rejects_injected_observer_in_quiet_mode(self):
        model = Fixture(TWS, present=False)
        args = model.args()
        args.test_quiet_paper_ui = True
        observer = Mock()
        with (
            patch.object(tws, 'WindowsIdentityAPI', return_value=model.identity),
            patch.object(tws, 'WindowsBackend', model.backend),
            patch.object(tws, 'PaperJAB') as bridge,
            patch.object(os, 'getppid', return_value=1),
            patch.object(os, 'getpid', return_value=2),
        ):
            with self.assertRaisesRegex(RuntimeError, 'COEXISTENCE_CONTEXT_REQUIRED'):
                tws.worker(args, observer=observer)
            bridge.assert_not_called()
            observer.assert_not_called()


class QuietProtocolTests(unittest.TestCase):
    @staticmethod
    def invoke(status, *, command=COMMAND, stderr=b''):
        reply = subprocess.CompletedProcess(command, 0, status.value.encode(), stderr)
        with (
            patch.object(native.subprocess, 'run', return_value=reply) as runner,
            redirect_stdout(io.StringIO()),
        ):
            try:
                return native.run_worker(command)
            finally:
                runner.assert_called_once()

    def test_quiet_only_accepts_ui_or_unknown(self):
        command = (*COMMAND, native.TWS_QUIET_FLAG)
        for status in Observation:
            with self.subTest(status=status):
                if status in (Observation.PAPER_UI_AUTHENTICATED, Observation.UNKNOWN):
                    self.assertEqual(self.invoke(status, command=command), status)
                else:
                    with self.assertRaisesRegex(RuntimeError, 'JAB_WORKER_PROTOCOL'):
                        self.invoke(status, command=command)

    def test_quiet_click_markers_denied(self):
        command = (*COMMAND, native.TWS_QUIET_FLAG)
        for marker in (b'DATA_CLICK_ATTEMPTED', b'CLOSE_CLICK_ATTEMPTED'):
            with self.subTest(marker=marker):
                with self.assertRaisesRegex(RuntimeError, 'JAB_WORKER_PROTOCOL'):
                    self.invoke(Observation.PAPER_UI_AUTHENTICATED,
                                command=command, stderr=marker)

    def test_legacy_mode_rejects_quiet_observation(self):
        for command in (BASE, COMMAND, GATEWAY_CMD):
            with self.subTest(command=command):
                with self.assertRaisesRegex(RuntimeError, 'JAB_WORKER_PROTOCOL'):
                    self.invoke(Observation.PAPER_UI_AUTHENTICATED, command=command)

    def test_quiet_flag_tws_coexistence_only(self):
        with patch.object(native.subprocess, 'run') as runner:
            for command in (BASE, GATEWAY_CMD):
                with self.subTest(command=command):
                    with self.assertRaisesRegex(RuntimeError, 'JAB_WORKER_PROTOCOL'):
                        native.run_worker((*command, native.TWS_QUIET_FLAG))
            runner.assert_not_called()
        with self.assertRaisesRegex(ValueError, 'QUIET_TWS_PROFILE_REQUIRED'):
            acceptance.make_factory(GATEWAY, quiet_tws=True)


@contextmanager
def session(*, fault=None, quiet_tws=True):
    with tempfile.TemporaryDirectory() as tmp, patch.dict(
        os.environ, {'LOCALAPPDATA': tmp},
    ):
        paths = setup_paths(Path(tmp))
        directory = acceptance.fence_directory(TWS)
        directory.mkdir(parents=True)
        AuthFence(directory).provision()
        model = CoexistenceIO(TWS, paths)
        permission = RecoveryPermission()
        lease = permission.enable()
        if lease is None:
            raise AssertionError('LEASE_REQUIRED')
        calls = []
        persisted = {}

        def exchange(frame, command, deadline):
            outcome = model.exchange(frame, command, deadline)
            model.observation = Observation.CONNECTED
            return outcome

        def observe(command):
            actual = model.observe(command)
            quiet = native.TWS_QUIET_FLAG in command
            calls.append((model.now, quiet, actual))
            if model.now == 20 and (
                (quiet and fault == 'live_failure') or fault == 'legacy_failure'
            ):
                # Реальний протокол пасивного worker в момент руйнування UI.
                record = (
                    b'JAB_WORKER_DIAG; TYPE=RuntimeError; CODE=CHILD_UNAVAILABLE; '
                    b'SITE=tws_ready_probe; LINE=112'
                )
                reply = subprocess.CompletedProcess(command, 2, record, b'')
                with patch.object(native.subprocess, 'run', return_value=reply):
                    return native.run_worker(command)
            if not quiet:
                return (Observation.PAPER_UI_AUTHENTICATED
                        if model.now == 5 and fault == 'pending_ui' else actual)
            if model.now == 20:
                if fault == 'exit':
                    model.lose()
                    raise RuntimeError('JAB_WORKER_FAILED')
                if fault == 'unknown':
                    return Observation.UNKNOWN
                if fault == 'wrong_result':
                    return Observation.LOGIN
            return Observation.PAPER_UI_AUTHENTICATED

        output = io.StringIO()
        factory = acceptance.make_factory(TWS, quiet_tws=quiet_tws)
        with (
            patch.object(acceptance, 'WindowsAPI', return_value=model.inventory),
            patch.object(acceptance, 'WindowsIdentityAPI', return_value=model),
            patch.object(acceptance, 'current_session_id', return_value=2),
            patch.object(acceptance.subprocess, 'Popen', side_effect=model.launch),
            patch.object(acceptance.gateway_auth, 'exchange_active', exchange),
            patch.object(acceptance, 'run_worker', observe),
            patch.object(acceptance, 'is_login_window', model.login_ready),
            patch.object(acceptance, 'monotonic', lambda: model.now),
            redirect_stdout(output),
            CredentialStore() as store,
        ):
            acceptance.preflight(TWS, paths)
            store.put(TWS, bytearray(b'fixture-user'), bytearray(b'fixture-pass'))
            with factory(TWS, paths, store, permission, lease) as callback:
                tick = cast(Callable[[], CycleResult], callback)

                def step(now):
                    model.now = now
                    return tick()

                yield model, persisted, step, calls, output
            with AuthFence(directory) as fence:
                persisted["pending"] = fence.pending()


class QuietSessionTests(unittest.TestCase):
    def start(self, step):
        self.assertEqual(step(0).process, State.MISSING_GRACE)
        self.assertEqual(step(3).process, State.STARTING)
        self.assertTrue(step(4).submitted)
        self.assertEqual(step(5).auth, AuthState.READY)

    def test_one_full_probe_per_pid_and_recovery(self):
        with session() as data:
            model, persisted, step, calls, output = data
            self.start(step)
            for now in (6, 7, 8):
                self.assertEqual(step(now).auth, AuthState.PAPER_UI_LAST_READY)
            model.lose()
            self.assertEqual(step(20).process, State.MISSING_GRACE)
            self.assertEqual(step(23).process, State.STARTING)
            self.assertTrue(step(24).submitted)
            self.assertEqual(step(25).auth, AuthState.READY)
            self.assertEqual(step(26).auth, AuthState.PAPER_UI_LAST_READY)
            self.assertEqual((model.launches, model.submissions), (2, 2))
            self.assertTrue(all(not any(frame) for frame in model.frames))
        self.assertEqual([now for now, quiet, observed in calls
                          if not quiet and observed == Observation.CONNECTED], [5, 25])
        self.assertEqual([now for now, quiet, _ in calls if quiet], [6, 7, 8, 26])
        self.assertFalse(persisted["pending"])
        self.assertIn('BROKER_READY_NOT_RECHECKED', output.getvalue())

    def test_unknown_without_fallback_or_submit(self):
        with session(fault='unknown') as data:
            model, _directory, step, calls, _output = data
            self.start(step)
            self.assertEqual(step(20).auth, AuthState.UNKNOWN)
            self.assertEqual(step(21).auth, AuthState.PAPER_UI_LAST_READY)
            self.assertEqual((model.launches, model.submissions), (1, 1))
            self.assertTrue(all(quiet for now, quiet, _ in calls if now >= 20))

    def test_wrong_quiet_status_or_live_failure_blocks(self):
        for fault in ('wrong_result', 'live_failure'):
            with self.subTest(fault=fault), session(fault=fault) as data:
                model, _directory, step, _calls, _output = data
                self.start(step)
                if model.child is None:
                    self.fail('CHILD_REQUIRED')
                with patch.object(
                    model.child, 'wait', create=True,
                    side_effect=subprocess.TimeoutExpired('fixture', 1.0),
                ) as waiting:
                    self.assertEqual(step(20).auth, AuthState.OPERATOR_REQUIRED)
                self.assertEqual(waiting.call_count, int(fault == 'live_failure'))
                self.assertEqual(step(40).auth, AuthState.OPERATOR_REQUIRED)
                self.assertEqual((model.launches, model.submissions), (1, 1))

    def test_exit_during_quiet_uses_same_confirmed_exit_path(self):
        with session(fault='exit') as data:
            model, _directory, step, _calls, output = data
            self.start(step)
            self.assertEqual(step(20).auth, AuthState.STARTING)
            self.assertEqual((model.launches, model.submissions), (1, 1))
            self.assertEqual(step(21).process, State.MISSING_GRACE)
            self.assertEqual(step(24).process, State.STARTING)
            self.assertTrue(step(25).submitted)
            self.assertEqual(step(26).auth, AuthState.READY)
            self.assertEqual(step(27).auth, AuthState.PAPER_UI_LAST_READY)
            self.assertEqual((model.launches, model.submissions), (2, 2))
        self.assertIn('READY_EXIT_CONFIRMED', output.getvalue())

    def test_pending_cannot_be_resolved_by_ui_only(self):
        with session(fault='pending_ui') as data:
            model, persisted, step, calls, output = data
            self.assertEqual(step(0).process, State.MISSING_GRACE)
            self.assertEqual(step(3).process, State.STARTING)
            self.assertTrue(step(4).submitted)
            self.assertEqual(step(5).auth, AuthState.UNKNOWN)
            self.assertEqual((model.launches, model.submissions), (1, 1))
            self.assertFalse(any(quiet for _, quiet, _ in calls))
        self.assertTrue(persisted["pending"])
        self.assertIn('STATE=UNKNOWN; FENCE_PENDING=True', output.getvalue())

    def test_default_behavior_unchanged(self):
        with session(quiet_tws=False) as data:
            model, _directory, step, calls, _output = data
            self.start(step)
            self.assertEqual(step(6).auth, AuthState.READY)
            self.assertEqual(step(7).auth, AuthState.READY)
            self.assertFalse(any(quiet for _, quiet, _ in calls))
            self.assertEqual((model.launches, model.submissions), (1, 1))


if __name__ == '__main__':
    unittest.main()
