"""G06-26: TEST_ONLY контракт AuthFence для кандидата Paper-форми TWS."""

import tempfile
import unittest
from pathlib import Path

from guardian.auth_fence import AuthFence
from guardian.tws_form import FORM_CANDIDATE, Control, check_form

VISIBLE = frozenset({"showing", "visible", "focusable"})
ENABLED = VISIBLE | {"enabled"}
CHECKED = ENABLED | {"checked"}
PAPER = (
    Control("Paper Trading", "toggle button", CHECKED),
    Control("Live Trading", "toggle button", ENABLED),
    Control("Paper Log In", "push button", VISIBLE),
)
LIVE = (
    Control("Paper Trading", "toggle button", ENABLED),
    Control("Live Trading", "toggle button", CHECKED),
    Control("Log In", "push button", VISIBLE),
)
FIELDS = (("text", True), ("password text", True))


def mock_attempt(fence, controls, fields, permitted, action):
    """Лише модель послідовності; action — синтетичний callback тесту."""
    if fence.pending() or permitted is not True:
        return False
    if check_form(controls, fields) != FORM_CANDIDATE:
        return False
    fence.arm()
    action()
    return True


class TWSFenceTests(unittest.TestCase):
    def setUp(self):
        self.folder = tempfile.TemporaryDirectory(prefix="lge-g06-26-")
        self.addCleanup(self.folder.cleanup)
        self.directory = Path(self.folder.name)
        self.fence = AuthFence(self.directory)
        self.fence.provision()
        self.actions = 0

    def action(self):
        self.assertTrue(self.fence.pending())
        self.actions += 1

    def test_no_permission(self):
        with self.fence:
            self.assertFalse(
                mock_attempt(self.fence, PAPER, FIELDS, False, self.action)
            )
            self.assertFalse(self.fence.pending())
        self.assertEqual(self.actions, 0)

    def test_live_blocks(self):
        with self.fence:
            self.assertFalse(mock_attempt(self.fence, LIVE, FIELDS, True, self.action))
            self.assertFalse(self.fence.pending())
        self.assertEqual(self.actions, 0)

    def test_invalid_fields_block(self):
        with self.fence:
            self.assertFalse(
                mock_attempt(self.fence, PAPER, FIELDS[:1], True, self.action)
            )
            self.assertFalse(self.fence.pending())
        self.assertEqual(self.actions, 0)

    def test_arm_before_mock_and_no_repeat(self):
        with self.fence:
            self.assertTrue(mock_attempt(self.fence, PAPER, FIELDS, True, self.action))
            self.assertTrue(self.fence.pending())
            self.assertFalse(mock_attempt(self.fence, PAPER, FIELDS, True, self.action))
        self.assertEqual(self.actions, 1)

    def test_failure_retains_pending(self):
        def fail():
            self.action()
            raise RuntimeError("MOCK_FAILURE")

        with self.fence:
            with self.assertRaisesRegex(RuntimeError, "MOCK_FAILURE"):
                mock_attempt(self.fence, PAPER, FIELDS, True, fail)
            self.assertTrue(self.fence.pending())
        with AuthFence(self.directory) as reopened:
            self.assertTrue(reopened.pending())
            self.assertFalse(mock_attempt(reopened, PAPER, FIELDS, True, self.action))
            with self.assertRaisesRegex(RuntimeError, "FENCE_OPERATOR_REQUIRED"):
                reopened.resolve_ready()
        self.assertEqual(self.actions, 1)

    def test_same_owner_mock_ready(self):
        with self.fence:
            self.assertTrue(mock_attempt(self.fence, PAPER, FIELDS, True, self.action))
            # READY тут лише модельний сигнал, не результат реального TWS.
            self.fence.resolve_ready()
            self.assertFalse(self.fence.pending())
        with AuthFence(self.directory) as reopened:
            self.assertFalse(reopened.pending())
        self.assertEqual(self.actions, 1)


if __name__ == "__main__":
    unittest.main()
