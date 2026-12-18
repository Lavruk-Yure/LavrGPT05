"""G07-05B-05D-17 TEST_ONLY: доказ exit незалежно від діагностики worker."""

import unittest

from guardian.tests import test_g07_05b05d14 as fixture

BLOCKED_REPLY: bytes = b"G05-20B2A BLOCKED; NO_ACTIONS; STATE=UNKNOWN\n"


def unavailable_reply(_pid, _fault) -> tuple[int, bytes]:
    record = (
        b"JAB_WORKER_DIAG; TYPE=RuntimeError; CODE=CHILD_UNAVAILABLE; "
        b"SITE=jab_ready_probe; LINE=69"
    )
    return 2, record + b"\n" + BLOCKED_REPLY


def opaque_reply(_pid, _fault) -> tuple[int, bytes]:
    return 2, BLOCKED_REPLY


class GatewayPassiveFailureTests(unittest.TestCase):
    def test_child_unavailable_can_recover_after_proof(self):
        log = fixture.check_case(
            self,
            "late_exit",
            waits=True,
            recovers=True,
            reply_factory=unavailable_reply,
        )
        self.assertIn("CODE=CHILD_UNAVAILABLE", log)

    def test_child_unavailable_with_live_child_denies_restart(self):
        log = fixture.check_case(
            self,
            "live_child",
            waits=True,
            reply_factory=unavailable_reply,
        )
        self.assertIn("REASON=CHILD_STILL_RUNNING", log)

    def test_no_diagnostic_can_recover_after_proof(self):
        log = fixture.check_case(
            self,
            "late_exit",
            waits=True,
            recovers=True,
            reply_factory=opaque_reply,
        )
        self.assertIn("STATUS=NO_STRUCTURED_DIAG", log)

    def test_no_diagnostic_and_unconfirmed_exit_remain_blocked(self):
        log = fixture.check_case(
            self,
            "unconfirmed_exit",
            waits=True,
            reply_factory=opaque_reply,
        )
        self.assertIn("REASON=CHILD_EXIT_UNCONFIRMED", log)

    def test_child_unavailable_and_changed_lge_remain_blocked(self):
        log = fixture.check_case(
            self,
            "lge_changed",
            waits=True,
            reply_factory=unavailable_reply,
        )
        self.assertIn("REASON=EXIT_PROOF_FAILED", log)


if __name__ == "__main__":
    unittest.main()
