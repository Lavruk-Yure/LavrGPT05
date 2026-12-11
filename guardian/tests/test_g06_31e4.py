"""Контроль входу та завершення явної сесії; без Windows I/O."""

import contextlib
import io
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState
from guardian.guardian_core import State
from guardian.recovery_cycle import CycleResult
from guardian import tws_recovery_session as session


class SessionTests(unittest.TestCase):
    def test_provision_never_replaces_pending(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "recovery" / "auth_fence.sqlite3"
            with patch.object(session, "fence_path", return_value=path):
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(session.provision(), 0)
                with AuthFence(path.parent) as fence:
                    fence.arm()
                with self.assertRaises(FileExistsError):
                    session.provision()
                with AuthFence(path.parent) as fence:
                    self.assertTrue(fence.pending())

    def test_monitor_requires_single_own_submission(self):
        old, new = Mock(pid=1), Mock(pid=2)
        backend = Mock(launch_count=0)
        adapter = Mock()
        adapter.launched_here.return_value = True
        adapter.fence.pending.return_value = False
        cycle = Mock(guard=Mock(target=new))
        results = iter((CycleResult(State.STARTING, AuthState.STARTING),
                        CycleResult(State.RUNNING, AuthState.AUTHENTICATING, True),
                        CycleResult(State.RUNNING, AuthState.READY)))

        def tick(**_kw):
            backend.launch_count = 1
            return next(results)

        cycle.tick.side_effect = tick
        with patch.object(session, "wait_login") as wait:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(session.monitor(cycle, backend, adapter, old,
                                                 clock=lambda: 0,
                                                 pause=lambda _: None), 0)
            wait.assert_called_once()
        cycle.tick.assert_called_with(authorize_submission=True)

    def test_ready_without_submit_is_not_acceptance(self):
        cycle = Mock(guard=Mock())
        cycle.tick.return_value = CycleResult(State.RUNNING, AuthState.READY)
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, "RECOVERY_PROOF_MISSING"):
                session.monitor(cycle, Mock(launch_count=0), Mock(), Mock(),
                                clock=lambda: 0, pause=lambda _: None)
