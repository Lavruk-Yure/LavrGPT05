"""G05-19: переходи станів та консервативна класифікація READY."""

import unittest

from guardian.auth_state_machine import (
    AuthMachine,
    AuthState,
    Decision,
    Observation,
    StatusRows,
    classify,
    status_rows,
)
from guardian.guardian_credentials import CredentialStore

PORTS = ("NOT_LISTENING", "LISTENING_OWNED")
EMPTY = ("NOT_LISTENING", "NOT_LISTENING")
ROWS = StatusRows("connected", "on: [redacted]", "inactive: [redacted]")


def hit(path, role, name, showing=True):
    return path, role, name, None, False, showing


def sample_hits():
    return [
        hit((), "frame", "ibkr gateway"),
        hit((0, 1, 0, 0), "label", "purpose"),
        hit((0, 1, 0, 1), "label", "status"),
        hit((0, 1, 1, 0), "label", "interactive brokers api server"),
        hit((0, 1, 1, 1, 1), "label", "connected"),
        hit((0, 1, 2, 0), "label", "market data farm"),
        hit((0, 1, 2, 1, 1), "label", "on: [redacted]"),
        hit((0, 1, 3, 0), "label", "historical data farm"),
        hit((0, 1, 3, 1, 1), "label", "inactive: [redacted]"),
    ]


def tick(machine, observation, now=0, *, run=True, credentials=True, arm=True):
    return machine.step(
        observation,
        now=now,
        run=run,
        credentials_present=credentials,
        authorize_submission=arm,
    )


class G0519Tests(unittest.TestCase):
    def test_start_and_wait_credentials(self):
        machine = AuthMachine()
        self.assertEqual(tick(machine, Observation.STARTING).state, AuthState.STARTING)
        self.assertEqual(
            tick(machine, Observation.LOGIN, credentials=False),
            Decision(AuthState.WAIT_CREDENTIALS),
        )

    def test_no_explicit_permission(self):
        self.assertEqual(
            tick(AuthMachine(), Observation.LOGIN, arm=False),
            Decision(AuthState.WAIT_LOGIN),
        )

    def test_ram_only_presence(self):
        machine = AuthMachine()
        with CredentialStore() as store:
            store.put("IB_GATEWAY", bytearray(b"test"), bytearray(b"dummy"))
            available = store.has_credentials("IB_GATEWAY")
            self.assertTrue(
                tick(machine, Observation.LOGIN, credentials=available).submit_once
            )
        self.assertFalse(store.has_credentials("IB_GATEWAY"))

    def test_success_flow(self):
        machine = AuthMachine()
        self.assertEqual(
            tick(machine, Observation.LOGIN), Decision(AuthState.AUTHENTICATING, True)
        )
        self.assertEqual(
            tick(machine, Observation.LOGIN, 1), Decision(AuthState.AUTHENTICATING)
        )
        machine.report_submission(reported=True, now=2)
        self.assertEqual(
            tick(machine, Observation.WAIT_API, 3).state, AuthState.WAIT_API
        )
        self.assertEqual(
            tick(machine, Observation.CONNECTED, 4), Decision(AuthState.READY)
        )
        self.assertEqual(
            tick(machine, Observation.CONNECTED, 200).state, AuthState.READY
        )

    def test_mfa_requires_observation(self):
        machine = AuthMachine()
        tick(machine, Observation.LOGIN)
        machine.report_submission(reported=True, now=1)
        self.assertEqual(tick(machine, Observation.UNKNOWN, 2).state, AuthState.UNKNOWN)
        self.assertEqual(tick(machine, Observation.MFA, 3).state, AuthState.WAIT_AUTH)
        self.assertEqual(tick(machine, Observation.CONNECTED, 4).state, AuthState.READY)

    def test_pending_result_not_ready(self):
        machine = AuthMachine()
        tick(machine, Observation.LOGIN)
        self.assertEqual(
            tick(machine, Observation.CONNECTED, 1).state, AuthState.AUTHENTICATING
        )

    def test_uncertain_click_latched(self):
        machine = AuthMachine()
        tick(machine, Observation.LOGIN)
        machine.report_submission(reported=False, now=1)
        self.assertEqual(
            tick(machine, Observation.LOGIN, 2), Decision(AuthState.OPERATOR_REQUIRED)
        )
        self.assertEqual(
            tick(machine, Observation.CONNECTED, 3).state, AuthState.OPERATOR_REQUIRED
        )

    def test_timeout_no_retry(self):
        machine = AuthMachine(auth_timeout=5)
        tick(machine, Observation.LOGIN)
        machine.report_submission(reported=True, now=1)
        self.assertEqual(
            tick(machine, Observation.MFA, 5), Decision(AuthState.OPERATOR_REQUIRED)
        )
        self.assertFalse(tick(machine, Observation.LOGIN, 6).submit_once)

    def test_unreported_timeout(self):
        machine = AuthMachine(auth_timeout=5)
        tick(machine, Observation.LOGIN)
        self.assertEqual(
            tick(machine, Observation.UNKNOWN, 5).state, AuthState.OPERATOR_REQUIRED
        )

    def test_stop_does_not_rearm(self):
        machine = AuthMachine()
        self.assertEqual(
            tick(machine, Observation.LOGIN, run=False), Decision(AuthState.STOP)
        )
        self.assertTrue(tick(machine, Observation.LOGIN, 1).submit_once)
        self.assertEqual(
            tick(machine, Observation.LOGIN, 2, run=False).state, AuthState.STOP
        )
        self.assertEqual(
            tick(machine, Observation.LOGIN, 3), Decision(AuthState.OPERATOR_REQUIRED)
        )

    def test_broker_loss_no_login_or_restart(self):
        machine = AuthMachine()
        self.assertEqual(tick(machine, Observation.CONNECTED).state, AuthState.READY)
        self.assertEqual(
            tick(machine, Observation.DISCONNECTED, 1), Decision(AuthState.WAIT_BROKER)
        )
        self.assertEqual(tick(machine, Observation.CONNECTED, 2).state, AuthState.READY)
        self.assertEqual(
            tick(machine, Observation.LOGIN, 3), Decision(AuthState.OPERATOR_REQUIRED)
        )

    def test_external_auth_activity_does_not_arm(self):
        for observation in (
            Observation.MFA,
            Observation.WAIT_API,
            Observation.DISCONNECTED,
        ):
            machine = AuthMachine()
            tick(machine, observation)
            self.assertEqual(
                tick(machine, Observation.LOGIN, 1),
                Decision(AuthState.OPERATOR_REQUIRED),
            )

    def test_conflict_latched(self):
        machine = AuthMachine()
        self.assertEqual(tick(machine, Observation.CONFLICT).state, AuthState.BLOCKED)
        self.assertFalse(tick(machine, Observation.LOGIN, 1).submit_once)

    def test_invalid_clock_and_flags(self):
        machine = AuthMachine()
        with self.assertRaises(ValueError):
            AuthMachine(auth_timeout=float("nan"))
        with self.assertRaises(ValueError):
            # noinspection PyTypeChecker
            tick(machine, Observation.LOGIN, run="False")
        tick(machine, Observation.STARTING, 2)
        with self.assertRaises(ValueError):
            tick(machine, Observation.LOGIN, 1)

    def test_report_without_pending(self):
        with self.assertRaisesRegex(RuntimeError, "NO_PENDING_SUBMISSION"):
            AuthMachine().report_submission(reported=True, now=0)

    def test_real_tree_layout(self):
        self.assertEqual(status_rows(sample_hits()), ROWS)
        self.assertEqual(classify(ROWS, PORTS, PORTS), Observation.CONNECTED)

    def test_unrelated_status_cannot_supply_ready(self):
        hits = sample_hits()
        hits[4] = hit((8, 0, 0), "label", "connected")
        self.assertIsNone(status_rows(hits))

    def test_missing_hidden_duplicate_rows(self):
        hits = sample_hits()
        self.assertIsNone(status_rows(hits[:-1]))
        hidden = [*hits[:-1], hit(hits[-1][0], "label", "inactive", False)]
        self.assertIsNone(status_rows(hidden))
        self.assertIsNone(status_rows([*hits, hits[4]]))

    def test_dialog_or_login_blocks_ready(self):
        hits = sample_hits()
        self.assertIsNone(status_rows([*hits, hit((9,), "dialog", None)]))
        login = hit((9,), "push button", "paper log in")
        self.assertIsNone(status_rows([*hits, login]))

    def test_farms_off_not_restart(self):
        rows = StatusRows("connected", "off", "inactive")
        self.assertEqual(classify(rows, PORTS, PORTS), Observation.CONNECTED)

    def test_disconnected_and_connecting(self):
        for api, expected in (
            ("disconnected", Observation.DISCONNECTED),
            ("connecting", Observation.WAIT_API),
        ):
            rows = StatusRows(api, "off", "inactive")
            self.assertEqual(classify(rows, PORTS, PORTS), expected)

    def test_port_mismatch_and_unknown(self):
        self.assertEqual(classify(ROWS, EMPTY, PORTS), Observation.UNKNOWN)
        self.assertEqual(classify(ROWS, EMPTY, EMPTY), Observation.UNKNOWN)
        unknown = ("NOT_LISTENING", "UNKNOWN")
        self.assertEqual(classify(ROWS, unknown, unknown), Observation.UNKNOWN)
        live = ("LISTENING_OWNED", "NOT_LISTENING")
        self.assertEqual(classify(ROWS, live, live), Observation.CONFLICT)
        conflict = ("NOT_LISTENING", "LISTENER_CONFLICT")
        self.assertEqual(classify(ROWS, conflict, conflict), Observation.CONFLICT)

    def test_port_alone_not_ready(self):
        self.assertEqual(classify(None, PORTS, PORTS), Observation.UNKNOWN)


if __name__ == "__main__":
    unittest.main()
