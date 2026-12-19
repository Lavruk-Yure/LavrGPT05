"""G07-05B-05G-39 TEST_ONLY: окремий бюджет пасивної фази TWS."""

import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian import tws_active_recovery as active
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_credentials import CredentialStore
from guardian.recovery_native_session import AUTH_TIMEOUT, GATEWAY, TWS
from guardian.tests.test_g06_31e3b import LoginJAB
from guardian.tests.test_g07_05b03d3 import CoexistenceIO, session
from guardian.tws_auth_diagnostics import Stage, WorkerDiagnostic


class DeadlineTests(unittest.TestCase):
    def setUp(self):
        self.clock = Mock(return_value=10)
        clock_patch = patch.object(active.time, "monotonic", self.clock)
        clock_patch.start()
        self.addCleanup(clock_patch.stop)

    def test_deadline_scope_and_validation(self):
        for deadline, coexistence in (
            (10, ["fixture"]),
            (71, ["fixture"]),
            (float("nan"), ["fixture"]),
            (float("inf"), ["fixture"]),
            (True, ["fixture"]),
            (50, None),
        ):
            with self.subTest(deadline=deadline, coexistence=coexistence):
                args = SimpleNamespace(
                    test_submit_deadline=deadline, test_coexistence=coexistence
                )
                with self.assertRaisesRegex(RuntimeError, "^AUTH_TIMEOUT$"):
                    active.checked_submit_deadline(args)
        args = SimpleNamespace(test_submit_deadline=70, test_coexistence=["fixture"])
        self.assertEqual(active.checked_submit_deadline(args), 70)
        self.assertIsNone(active.checked_submit_deadline(SimpleNamespace()))

    def check_form(self, *, expire_after=None, start_expired=False):
        bridge = LoginJAB()
        fence = Mock()
        fence.pending.return_value = True
        writes = []
        # noinspection PyProtectedMember
        original = bridge._set_text
        diagnostic = WorkerDiagnostic()
        if start_expired:
            self.clock.return_value = 70

        def set_text(vm, ref, buffer):
            nonempty = buffer[0] != "\0"
            if nonempty:
                writes.append(ref is bridge.password)
            result = original(vm, ref, buffer)
            if nonempty and len(writes) == expire_after:
                self.clock.return_value = 70
            return result

        with (
            patch.object(bridge, "_set_text", side_effect=set_text),
            CredentialStore() as store,
        ):
            store.put(TWS, bytearray(b"fixture-user"), bytearray(b"fixture-pass"))
            if expire_after is not None or start_expired:
                with self.assertRaisesRegex(RuntimeError, "^AUTH_TIMEOUT$"):
                    active.submit_form(
                        bridge,
                        1,
                        bridge.verify,
                        fence,
                        store,
                        diagnostic=diagnostic,
                        submit_deadline=70,
                    )
            else:
                active.submit_form(
                    bridge,
                    1,
                    bridge.verify,
                    fence,
                    store,
                    diagnostic=diagnostic,
                    submit_deadline=70,
                )
            if not start_expired:
                self.assertFalse(store.has_credentials(TWS))
        self.assertEqual(bridge.outstanding, 0)
        return bridge, fence, writes, diagnostic

    def test_expired_before_form_no_write_no_click(self):
        bridge, fence, writes, _ = self.check_form(start_expired=True)
        self.assertEqual(writes, [])
        self.assertEqual(bridge.clicks, [])
        fence.claim_submission.assert_not_called()

    def test_expired_between_fields_cleanup_without_click(self):
        bridge, fence, writes, _ = self.check_form(expire_after=1)
        self.assertEqual(writes, [False])
        self.assertEqual(bridge.filled, set())
        self.assertEqual(bridge.clicks, [])
        fence.claim_submission.assert_called_once()

    def test_expired_before_click_cleanup_without_click(self):
        bridge, fence, writes, diagnostic = self.check_form(expire_after=2)
        self.assertEqual(writes, [False, True])
        self.assertEqual(bridge.filled, set())
        self.assertEqual(bridge.clicks, [])
        self.assertEqual(diagnostic.stage, Stage.FORM_SUBMIT)
        fence.claim_submission.assert_called_once()

    def test_in_budget_one_submit(self):
        bridge, fence, writes, diagnostic = self.check_form()
        self.assertEqual(writes, [False, True])
        self.assertEqual(bridge.clicks, ["Paper Log In"])
        self.assertEqual(diagnostic.stage, Stage.CLICK_ATTEMPTED)
        fence.claim_submission.assert_called_once()


class ParentBudgetTests(unittest.TestCase):
    def test_deadline_wiring_for_both_profiles(self):
        self.assertEqual(AUTH_TIMEOUT, 240)
        original = CoexistenceIO.exchange
        for profile in (GATEWAY, TWS):
            with self.subTest(profile=profile):
                deadlines = []

                def exchange(io_model, frame, factory, deadline):
                    deadlines.append(deadline - io_model.now)
                    return original(io_model, frame, factory, deadline)

                with patch.object(CoexistenceIO, "exchange", exchange):
                    with session(profile) as (model, _permission, fence, step):
                        step(0)
                        step(1)
                        self.assertTrue(step(2).submitted)
                        self.assertTrue(fence.pending())
                        model.observation = Observation.CONNECTED
                        self.assertEqual(step(3).auth, AuthState.READY)
                        self.assertFalse(fence.pending())
                        self.assertEqual((model.launches, model.submissions), (1, 1))
                self.assertEqual(deadlines, [120])


if __name__ == "__main__":
    unittest.main()
