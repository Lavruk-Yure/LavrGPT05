"""G06-30C1 TEST_ONLY: одноразовий submit після модельного введення.

Production ProtectedSubmit і класифікатор; решта — моделі.
Без JAB, credentials, Windows API чи брокерських запитів.
"""

import unittest
from dataclasses import replace
from unittest.mock import Mock

from guardian.tws_form import Control
from guardian.tws_protected_submit import ProtectedSubmit

# Сумісність з попередніми C2/C3 тестами.
SubmitModel = ProtectedSubmit


class FenceModel:
    """Модель PENDING; не перевіряє дискову персистентність AuthFence."""

    def __init__(self, pending=False):
        self.armed = pending

    def pending(self):
        return self.armed

    def arm(self):
        self.armed = True


STATES = frozenset({"showing", "visible", "enabled", "focusable"})
PAPER = (
    Control("Live Trading", "toggle button", STATES),
    Control("Paper Trading", "toggle button", STATES | {"checked"}),
    Control("Paper Log In", "push button", STATES),
)
LIVE = (
    Control("Live Trading", "toggle button", STATES | {"checked"}),
    Control("Paper Trading", "toggle button", STATES),
    Control("Log In", "push button", STATES),
)
FIELDS = (("text", True), ("password text", True))
SNAPSHOT = PAPER, FIELDS, 7, ("click",)


class ProtectedSubmitTests(unittest.TestCase):
    def setUp(self):
        self.fence = FenceModel()
        self.model = SubmitModel(self.fence)
        self.verify = Mock()
        self.observe = Mock(return_value=SNAPSHOT)
        self.click = Mock(return_value=True)

    def prepare(self):
        self.assertTrue(self.model.begin(True))
        self.assertTrue(self.model.confirm_input(True))

    def submit(self):
        return self.model.submit(self.verify, self.observe, self.click)

    def assert_blocked(self):
        self.assertFalse(self.submit())
        self.click.assert_not_called()

    def test_paper_submit_once(self):
        self.prepare()
        self.click.side_effect = lambda _ref: self.fence.pending()
        self.assertTrue(self.submit())
        self.assertFalse(self.submit())
        self.assertFalse(self.model.begin(True))
        self.click.assert_called_once_with(7)
        self.assertEqual(self.observe.call_count, 2)
        self.assertTrue(self.fence.pending())

    def test_no_permission(self):
        self.assertFalse(self.model.begin(False))
        self.assert_blocked()
        self.assertFalse(self.fence.pending())

    def test_reopened_pending_blocks(self):
        self.fence.arm()
        self.assertFalse(self.model.begin(True))
        self.assertFalse(self.model.confirm_input(True))
        self.assert_blocked()

    def test_input_not_completed(self):
        self.assertTrue(self.model.begin(True))
        self.assert_blocked()

    def test_input_failed(self):
        self.assertTrue(self.model.begin(True))
        self.assertFalse(self.model.confirm_input(False))
        self.assertFalse(self.model.confirm_input(True))
        self.assert_blocked()
        self.assertTrue(self.fence.pending())

    def test_live_blocks(self):
        self.prepare()
        self.observe.return_value = LIVE, FIELDS, 7, ("click",)
        self.assert_blocked()

    def test_disabled_button_blocks(self):
        self.prepare()
        controls = PAPER[:2] + (replace(PAPER[2], states=STATES - {"enabled"}),)
        self.observe.return_value = controls, FIELDS, 7, ("click",)
        self.assert_blocked()

    def test_duplicate_button_blocks(self):
        self.prepare()
        self.observe.return_value = PAPER + (PAPER[2],), FIELDS, 7, ("click",)
        self.assert_blocked()

    def test_action_ambiguity_blocks(self):
        self.prepare()
        self.observe.return_value = PAPER, FIELDS, 7, ("click", "other")
        self.assert_blocked()

    def test_changed_button_blocks(self):
        self.prepare()
        self.observe.side_effect = [SNAPSHOT, (PAPER, FIELDS, 8, ("click",))]
        self.assert_blocked()

    def test_identity_change_blocks(self):
        self.prepare()
        self.verify.side_effect = [None] * 4 + [RuntimeError("IDENTITY_CHANGED")]
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            self.submit()
        self.assert_blocked()
        self.assertTrue(self.fence.pending())

    def test_fence_lost_blocks(self):
        self.prepare()

        def observe():
            if self.observe.call_count == 2:
                self.fence.armed = False
            return SNAPSHOT

        self.observe.side_effect = observe
        self.assert_blocked()

    def test_click_exception_no_retry(self):
        self.prepare()
        self.click.side_effect = RuntimeError("MOCK_CLICK_ERROR")
        with self.assertRaisesRegex(RuntimeError, "MOCK_CLICK_ERROR"):
            self.submit()
        self.assertFalse(self.submit())
        self.click.assert_called_once_with(7)
        self.assertTrue(self.fence.pending())

    def test_click_false_no_retry(self):
        self.prepare()
        self.click.return_value = False
        self.assertFalse(self.submit())
        self.assertFalse(self.submit())
        self.click.assert_called_once_with(7)
        self.assertTrue(self.fence.pending())


if __name__ == "__main__":
    unittest.main()
