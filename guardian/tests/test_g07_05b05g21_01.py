"""G07-05B-05G-21-01 TEST_ONLY: гонка завершення TWS після тихого READY."""

import subprocess
import unittest
from unittest.mock import patch

from guardian.auth_state_machine import AuthState
from guardian.guardian_core import State
from guardian.process_monitor import ProcessIdentity
from guardian.tests.test_g07_05b05g19 import session


class QuietExitWaitTests(unittest.TestCase):
    def check_case(self, fault, *, quiet_tws=True):
        recover = fault == 'late_exit' and quiet_tws
        worker_fault = 'live_failure' if quiet_tws else 'legacy_failure'
        with session(fault=worker_fault, quiet_tws=quiet_tws) as data:
            model, persisted, step, calls, output = data
            if fault == 'lge_changed':
                model.add_lge()
            self.assertEqual(step(0).process, State.MISSING_GRACE)
            self.assertEqual(step(3).process, State.STARTING)
            self.assertTrue(step(4).submitted)
            self.assertEqual(step(5).auth, AuthState.READY)
            self.assertEqual(
                step(6).auth,
                AuthState.PAPER_UI_LAST_READY if quiet_tws else AuthState.READY,
            )
            old_child, old_target = model.child, model.target
            if old_child is None or old_target is None:
                self.fail('CHILD_AND_TARGET_REQUIRED')
            old_lge = dict(model.lge_identities)

            def wait_child(timeout):
                self.assertEqual(timeout, 1.0)
                # У момент відмови JAB процес ще існує.
                self.assertIsNone(old_child.poll())
                self.assertEqual(model.target, old_target)
                self.assertEqual((model.launches, model.submissions), (1, 1))
                if fault == 'live_child':
                    raise subprocess.TimeoutExpired('fixture', timeout)
                if fault == 'unconfirmed_exit':
                    return 0
                model.lose()
                if fault == 'replacement':
                    model.inventory.items.append(ProcessIdentity(
                        old_target.pid, old_target.executable, old_target.session_id,
                    ))
                if fault == 'lge_changed':
                    model.reuse_pid()
                return 0

            with patch.object(old_child, 'wait', create=True,
                              side_effect=wait_child) as waiting:
                outcome = step(20)
            self.assertEqual(waiting.call_count, int(quiet_tws))
            self.assertEqual((model.launches, model.submissions), (1, 1))
            if recover:
                self.assertEqual(outcome.auth, AuthState.STARTING)
                self.assertIsNone(outcome.process)
                self.assertEqual(step(21).process, State.MISSING_GRACE)
                self.assertEqual(step(24).process, State.STARTING)
                self.assertTrue(step(25).submitted)
                self.assertEqual(step(26).auth, AuthState.READY)
                self.assertEqual(step(27).auth, AuthState.PAPER_UI_LAST_READY)
                self.assertEqual((model.launches, model.submissions), (2, 2))
                self.assertNotEqual(model.child, old_child)
                if model.target is None:
                    self.fail('NEW_TARGET_REQUIRED')
                self.assertNotEqual(model.target.pid, old_target.pid)
                self.assertEqual(model.lge_identities, old_lge)
                self.assertEqual([now for now, quiet, _ in calls
                                  if now >= 20 and quiet], [20, 27])
            else:
                self.assertEqual(outcome.auth, AuthState.OPERATOR_REQUIRED)
                self.assertEqual(step(40).auth, AuthState.OPERATOR_REQUIRED)
                self.assertEqual((model.launches, model.submissions), (1, 1))
            self.assertTrue(all(not any(frame) for frame in model.frames))
        self.assertFalse(persisted['pending'])
        log = output.getvalue()
        self.assertIn('CODE=CHILD_UNAVAILABLE', log)
        self.assertIn('DATA_CLICK_ATTEMPTS=0; CLOSE_CLICK_ATTEMPTS=0', log)
        self.assertEqual('READY_EXIT_WAIT;' in log, quiet_tws)
        self.assertEqual('READY_EXIT_CONFIRMED;' in log, recover)
        if quiet_tws:
            self.assertIn('SOURCE=JAB_WORKER_FAILED; TIMEOUT=1.0', log)
        if recover:
            self.assertIn('NO_ACTION_THIS_TICK', log)
        return log

    def test_late_exit_relaunches_only_after_confirmed_proof(self):
        self.check_case('late_exit')

    def test_live_child_times_out_without_restart(self):
        log = self.check_case('live_child')
        self.assertIn('REASON=CHILD_STILL_RUNNING', log)

    def test_wait_return_is_not_exit_proof(self):
        log = self.check_case('unconfirmed_exit')
        self.assertIn('REASON=CHILD_EXIT_UNCONFIRMED', log)

    def test_pid_replacement_denies_restart(self):
        log = self.check_case('replacement')
        self.assertIn('REASON=EXIT_PROOF_FAILED', log)

    def test_changed_lge_identity_denies_restart(self):
        log = self.check_case('lge_changed')
        self.assertIn('REASON=EXIT_PROOF_FAILED', log)

    def test_nonquiet_tws_keeps_previous_policy(self):
        log = self.check_case('late_exit', quiet_tws=False)
        self.assertIn('REASON=CHILD_EXIT_UNCONFIRMED', log)


if __name__ == '__main__':
    unittest.main()
