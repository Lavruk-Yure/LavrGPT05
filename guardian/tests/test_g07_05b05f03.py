"""G07-05B-05F-03 TEST_ONLY: LGE startup після READY, без активних дій."""

import io
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from unittest.mock import patch

from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_core import State
from guardian.process_identity import NativeIdentity
from guardian.process_monitor import ProcessIdentity
from guardian.ready_lge_startup import ReadyLgeStartup
from guardian.recovery_cycle import RecoveryCycle
from guardian.recovery_native_session import GATEWAY, TWS
from guardian.tests import test_g07_05b03d3 as model_session
from guardian.tests.test_g07_05b03d3 import CoexistenceIO, session


def paper_cycle(core, adapter, store, **kwargs):
    hook = ReadyLgeStartup(adapter) if adapter.profile == GATEWAY else None
    return RecoveryCycle(
        core,
        adapter,
        store,
        test_ready_exit=adapter.confirm_ready_exit,
        test_ready_lge=hook,
        **kwargs,
    )


def add_member(model, pid, parent, *, sid=b"sid"):
    path = model.paths["LGE"]
    model.inventory.links[pid] = parent
    model.lge_identities[pid] = NativeIdentity(pid, path, 2, pid, sid)
    model.inventory.items.append(ProcessIdentity(pid, path, 2))


def ready(case, model, step, fence):
    case.assertEqual(step(0).process, State.MISSING_GRACE)
    case.assertEqual(step(1).process, State.STARTING)
    case.assertTrue(step(2).submitted)
    model.observation = Observation.CONNECTED
    case.assertEqual(step(3).auth, AuthState.READY)
    case.assertFalse(fence.pending())


def unchanged(case, model, fence):
    case.assertEqual((model.launches, model.submissions), (1, 1))
    case.assertFalse(fence.pending())
    case.assertTrue(all(not any(frame) for frame in model.frames))


class ReadyLgeStartupTests(unittest.TestCase):
    def test_parent_only_then_valid_pair_returns_ready_without_submit(self):
        output = io.StringIO()
        with (
            patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
            redirect_stdout(output),
            session(GATEWAY, lge=False) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            add_member(model, 10, 8)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            self.assertEqual(step(7).auth, AuthState.UNKNOWN)
            unchanged(self, model, fence)
            add_member(model, 11, 10)
            self.assertEqual(step(8).auth, AuthState.READY)
            self.assertEqual(step(9).auth, AuthState.READY)
            unchanged(self, model, fence)
            original = dict(model.lge_identities)
            model.lose()
            self.assertEqual(step(20).process, State.MISSING_GRACE)
            self.assertEqual(step(21).process, State.STARTING)
            self.assertTrue(step(22).submitted)
            model.observation = Observation.CONNECTED
            self.assertEqual(step(23).auth, AuthState.READY)
            self.assertEqual((model.launches, model.submissions), (2, 2))
            self.assertEqual(model.lge_identities, original)
            self.assertFalse(fence.pending())
        self.assertIn("LGE_STARTUP_WAIT;", output.getvalue())
        self.assertIn("LGE_STARTUP_CONFIRMED;", output.getvalue())

    def test_worker_failure_during_lge_appearance_rechecks_full_context(self):
        original_observe = CoexistenceIO.observe

        def observe(observer_model, command):
            if observer_model.now == 4:
                observer_model.check_context(command, "observe")
                add_member(observer_model, 10, 8)
                # Результат worker не надає дозволу на active dispatch.
                raise RuntimeError("JAB_WORKER_FAILED")
            return original_observe(observer_model, command)

        with (
            patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
            patch.object(CoexistenceIO, "observe", observe),
            session(GATEWAY, lge=False) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            add_member(model, 11, 10)
            self.assertEqual(step(5).auth, AuthState.READY)
            unchanged(self, model, fence)
            self.assertIn(("observe", ("10", "10", "11", "11")), model.stamps)

    def test_already_complete_pair_after_worker_race(self):
        original_observe = CoexistenceIO.observe

        def observe(observer_model, command):
            if observer_model.now == 4:
                observer_model.check_context(command, "observe")
                observer_model.add_lge()
                raise RuntimeError("JAB_WORKER_FAILED")
            return original_observe(observer_model, command)

        with (
            patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
            patch.object(CoexistenceIO, "observe", observe),
            session(GATEWAY, lge=False) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            self.assertEqual(step(5).auth, AuthState.READY)
            unchanged(self, model, fence)

    def test_pending_fence_during_wait_blocks_even_if_group_completes(self):
        with (
            patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
            session(GATEWAY, lge=False) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            add_member(model, 10, 8)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            fence.arm()
            add_member(model, 11, 10)
            self.assertEqual(step(5).auth, AuthState.OPERATOR_REQUIRED)
            self.assertTrue(fence.pending())
            self.assertEqual((model.launches, model.submissions), (1, 1))

    def test_foreign_single_lge_never_enters_wait(self):
        with (
            patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
            session(GATEWAY, lge=False) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            add_member(model, 10, 8, sid=b"foreign")
            self.assertEqual(step(4).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)

    def test_single_member_timeout_latches(self):
        with (
            patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
            session(GATEWAY, lge=False) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            add_member(model, 10, 8)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            self.assertEqual(step(13).auth, AuthState.UNKNOWN)
            self.assertEqual(step(14).auth, AuthState.OPERATOR_REQUIRED)
            add_member(model, 11, 10)
            self.assertEqual(step(15).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)

    def test_gateway_exit_while_waiting_does_not_launch(self):
        with (
            patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
            session(GATEWAY, lge=False) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            add_member(model, 10, 8)
            self.assertEqual(step(4).auth, AuthState.UNKNOWN)
            model.lose()
            self.assertEqual(step(5).auth, AuthState.OPERATOR_REQUIRED)
            self.assertEqual(step(30).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)

    def test_wrong_group_or_other_broker_never_confirms_ready(self):
        for fault in ("pid_reuse", "wrong_parent", "foreign_sid", "other_broker"):
            with (
                self.subTest(fault=fault),
                patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
                session(GATEWAY, lge=False) as data,
            ):
                model, _permission, fence, step = data
                ready(self, model, step, fence)
                add_member(model, 10, 8)
                self.assertEqual(step(4).auth, AuthState.UNKNOWN)
                add_member(model, 11, 10)
                if fault == "pid_reuse":
                    model.lge_identities[10] = replace(
                        model.lge_identities[10],
                        created=99,
                    )
                elif fault == "wrong_parent":
                    model.inventory.links[11] = 8
                elif fault == "foreign_sid":
                    model.lge_identities[11] = replace(
                        model.lge_identities[11],
                        sid=b"foreign",
                    )
                else:
                    model.inventory.items.append(
                        ProcessIdentity(300, model.paths[TWS], 2),
                    )
                self.assertEqual(step(5).auth, AuthState.OPERATOR_REQUIRED)
                unchanged(self, model, fence)

    def test_before_ready_pending_does_not_wait(self):
        with (
            patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
            session(GATEWAY, lge=False) as data,
        ):
            model, _permission, fence, step = data
            step(0)
            step(1)
            self.assertTrue(step(2).submitted)
            add_member(model, 10, 8)
            self.assertEqual(step(3).auth, AuthState.OPERATOR_REQUIRED)
            self.assertTrue(fence.pending())
            self.assertEqual((model.launches, model.submissions), (1, 1))

    def test_tws_does_not_gain_startup_grace(self):
        with (
            patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
            session(TWS, lge=False) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            add_member(model, 10, 8)
            self.assertEqual(step(4).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)

    def test_replaced_lge_member_does_not_gain_grace(self):
        with (
            patch.object(model_session, "RecoveryCycle", side_effect=paper_cycle),
            session(GATEWAY, lge=True) as data,
        ):
            model, _permission, fence, step = data
            ready(self, model, step, fence)
            model.inventory.items = [
                entry for entry in model.inventory.items if entry.pid != 11
            ]
            del model.lge_identities[11]
            model.lge_identities[10] = replace(model.lge_identities[10], created=99)
            self.assertEqual(step(4).auth, AuthState.OPERATOR_REQUIRED)
            unchanged(self, model, fence)


if __name__ == "__main__":
    unittest.main()
