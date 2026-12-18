"""G07-05B-05F-07 TEST_ONLY: завершення відомої групи LGE після READY."""

import io
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from unittest.mock import patch

from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_core import State
from guardian.process_monitor import ProcessIdentity
from guardian.recovery_native_session import GATEWAY, TWS
from guardian.tests import test_g07_05b03d3 as model_session
from guardian.tests.test_g07_05b03d3 import CoexistenceIO, session
from guardian.tests.test_g07_05b05f03 import (
    add_member, paper_cycle, ready, unchanged,
)


def remove_member(model, pid):
    model.inventory.items = [
        entry for entry in model.inventory.items if entry.pid != pid
    ]
    del model.lge_identities[pid]
    del model.inventory.links[pid]


class ReadyLgeShutdownTests(unittest.TestCase):
    def test_known_group_shrinks_after_gateway_recovery(self):
        output = io.StringIO()
        for first, last in ((11, 10), (10, 11)):
            with (
                self.subTest(first=first),
                patch.object(
                    model_session, 'RecoveryCycle', side_effect=paper_cycle,
                ),
                redirect_stdout(output),
                session(GATEWAY) as data,
            ):
                model, _permission, fence, step = data
                ready(self, model, step, fence)
                self.assertEqual(step(7).auth, AuthState.READY)
                model.lose()
                self.assertEqual(step(10).process, State.MISSING_GRACE)
                self.assertEqual(step(11).process, State.STARTING)
                self.assertTrue(step(12).submitted)
                model.observation = Observation.CONNECTED
                self.assertEqual(step(13).auth, AuthState.READY)
                target = model.target
                remove_member(model, first)
                self.assertEqual(step(14).auth, AuthState.UNKNOWN)
                self.assertEqual(step(18).auth, AuthState.UNKNOWN)
                remove_member(model, last)
                self.assertEqual(step(19).auth, AuthState.READY)
                self.assertEqual(step(20).auth, AuthState.READY)
                self.assertEqual(model.target, target)
                self.assertEqual((model.launches, model.submissions), (2, 2))
                self.assertFalse(fence.pending())
                self.assertIn(('observe', ('0', '0', '0', '0')), model.stamps)
                self.assertTrue(all(not any(frame) for frame in model.frames))
                # Наступний запуск LGE у тій самій RUN-сесії.
                add_member(model, 20, 8)
                self.assertEqual(step(21).auth, AuthState.UNKNOWN)
                add_member(model, 21, 20)
                self.assertEqual(step(22).auth, AuthState.READY)
                self.assertEqual(model.target, target)
                self.assertEqual((model.launches, model.submissions), (2, 2))
        self.assertIn('LGE_SHUTDOWN_WAIT;', output.getvalue())
        self.assertIn('LGE_SHUTDOWN_CONFIRMED;', output.getvalue())
        self.assertIn('LGE_STARTUP_CONFIRMED;', output.getvalue())

    def test_both_exit_during_passive_observation(self):
        original_observe = CoexistenceIO.observe

        def observe(observer_model, command):
            if observer_model.now == 4:
                observer_model.check_context(command, 'observe')
                remove_member(observer_model, 10)
                remove_member(observer_model, 11)
                raise RuntimeError('JAB_WORKER_FAILED')
            return original_observe(observer_model, command)

        with (
            patch.object(model_session, 'RecoveryCycle', side_effect=paper_cycle),
            patch.object(CoexistenceIO, 'observe', observe),
            session(GATEWAY) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            self.assertEqual(step(5).auth, AuthState.READY)
            unchanged(self, model, fence)

    def test_timeout_latches(self):
        with (
            patch.object(model_session, 'RecoveryCycle', side_effect=paper_cycle),
            session(GATEWAY) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            remove_member(model, 11)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            self.assertEqual(step(13).auth, AuthState.UNKNOWN)
            self.assertEqual(step(14).auth, AuthState.OPERATOR_REQUIRED)
            remove_member(model, 10)
            self.assertEqual(step(15).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)

    def test_member_replaced_before_wait_blocks(self):
        with (
            patch.object(model_session, 'RecoveryCycle', side_effect=paper_cycle),
            session(GATEWAY) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            remove_member(model, 11)
            remove_member(model, 10)
            add_member(model, 30, 8)
            self.assertEqual(step(4).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)

    def test_non_monotonic_inventory_during_wait_blocks(self):
        for fault in ('new_pid', 'pid_reuse', 'reappearance', 'foreign_sid',
                      'other_broker'):
            with (
                self.subTest(fault=fault),
                patch.object(
                    model_session, 'RecoveryCycle', side_effect=paper_cycle,
                ),
                session(GATEWAY) as data,
            ):
                model, _permission, fence, step = data
                ready(self, model, step, fence)
                remove_member(model, 11)
                self.assertEqual(step(4).auth, AuthState.UNKNOWN)
                if fault == 'new_pid':
                    remove_member(model, 10)
                    add_member(model, 30, 8)
                elif fault == 'pid_reuse':
                    model.lge_identities[10] = replace(
                        model.lge_identities[10], created=99,
                    )
                elif fault == 'reappearance':
                    add_member(model, 11, 10)
                elif fault == 'foreign_sid':
                    model.lge_identities[10] = replace(
                        model.lge_identities[10], sid=b'foreign',
                    )
                else:
                    model.inventory.items.append(
                        ProcessIdentity(300, model.paths[TWS], 2),
                    )
                self.assertEqual(step(5).auth, AuthState.OPERATOR_REQUIRED)
                unchanged(self, model, fence)

    def test_gateway_exit_during_shutdown_wait_blocks(self):
        with (
            patch.object(model_session, 'RecoveryCycle', side_effect=paper_cycle),
            session(GATEWAY) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            remove_member(model, 11)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            model.lose()
            remove_member(model, 10)
            self.assertEqual(step(5).auth, AuthState.OPERATOR_REQUIRED)
            self.assertEqual(step(20).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)

    def test_pending_fence_blocks_shutdown_confirmation(self):
        with (
            patch.object(model_session, 'RecoveryCycle', side_effect=paper_cycle),
            session(GATEWAY) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            remove_member(model, 11)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            fence.arm()
            remove_member(model, 10)
            self.assertEqual(step(5).auth, AuthState.OPERATOR_REQUIRED)
            self.assertTrue(fence.pending())
            self.assertEqual((model.launches, model.submissions), (1, 1))

    def test_absent_lge_without_connected_probe_blocks(self):
        with (
            patch.object(model_session, 'RecoveryCycle', side_effect=paper_cycle),
            session(GATEWAY) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            remove_member(model, 11)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            remove_member(model, 10)
            model.observation = Observation.LOGIN
            self.assertEqual(step(5).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)

    def test_unchanged_group_worker_failure_does_not_enter_wait(self):
        original_observe = CoexistenceIO.observe

        def observe(observer_model, command):
            if observer_model.now == 4:
                observer_model.check_context(command, 'observe')
                raise RuntimeError('JAB_WORKER_FAILED')
            return original_observe(observer_model, command)

        output = io.StringIO()
        with (
            patch.object(model_session, 'RecoveryCycle', side_effect=paper_cycle),
            patch.object(CoexistenceIO, 'observe', observe),
            redirect_stdout(output),
            session(GATEWAY) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            self.assertEqual(step(4).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)
        self.assertNotIn('LGE_SHUTDOWN_WAIT;', output.getvalue())

    def test_tws_shutdown_wait_not_enabled(self):
        with (
            patch.object(model_session, 'RecoveryCycle', side_effect=paper_cycle),
            session(TWS) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            remove_member(model, 11)
            self.assertEqual(step(4).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)


if __name__ == '__main__':
    unittest.main()
