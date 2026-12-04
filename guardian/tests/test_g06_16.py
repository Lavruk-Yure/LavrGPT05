"""G06-16 TEST_ONLY: модель класифікації режиму TWS (EN_ONLY)."""

import unittest
from dataclasses import replace

from guardian.tws_form import (
    BLOCKED,
    LIVE,
    LOGIN_STATES,
    MODE_STATES,
    PAPER,
    Control,
    classify,
)


def form(mode: str) -> tuple[Control, ...]:
    """Модель G06-11/12/13A/14: порожня форма, Login disabled."""
    return (
        Control("", "push button", MODE_STATES),
        Control(
            "Live Trading",
            "toggle button",
            MODE_STATES | ({"checked"} if mode == LIVE else set()),
        ),
        Control(
            "Paper Trading",
            "toggle button",
            MODE_STATES | ({"checked"} if mode == PAPER else set()),
        ),
        Control("", "check box", MODE_STATES),
        Control(
            "Paper Log In" if mode == PAPER else "Log In", "push button", LOGIN_STATES
        ),
        Control("", "push button", MODE_STATES),
        Control("More Options", "push button", MODE_STATES),
    )


def changed(controls, index, **kwargs):
    return (
        controls[:index]
        + (replace(controls[index], **kwargs),)
        + controls[index + 1 :]  # noqa
    )


class ModeClassifierTests(unittest.TestCase):
    def setUp(self):
        self.paper = form(PAPER)
        self.live = form(LIVE)

    def test_paper_empty_form(self):
        self.assertEqual(classify(self.paper), PAPER)

    def test_live_empty_form(self):
        self.assertEqual(classify(self.live), LIVE)

    def test_order_independent(self):
        self.assertEqual(classify(self.paper[::-1]), PAPER)

    def test_enabled_login_not_authorization(self):
        controls = changed(self.paper, 4, states=LOGIN_STATES | {"enabled"})
        self.assertEqual(classify(controls), PAPER)

    def test_mixed_unrelated_options(self):
        controls = changed(self.paper, 6, name="Больше опций")
        self.assertEqual(classify(controls), PAPER)

    def test_russian_mode_blocks(self):
        controls = changed(self.paper, 2, name="Тренировочная торговля")
        self.assertEqual(classify(controls), BLOCKED)

    def test_unknown_login_blocks(self):
        controls = changed(self.paper, 4, name="Вход в тренировочный счет")
        self.assertEqual(classify(controls), BLOCKED)

    def test_both_checked(self):
        controls = changed(self.paper, 1, states=MODE_STATES | {"checked"})
        self.assertEqual(classify(controls), BLOCKED)

    def test_neither_checked(self):
        controls = changed(self.paper, 2, states=MODE_STATES)
        self.assertEqual(classify(controls), BLOCKED)

    def test_selected_is_not_checked(self):
        controls = changed(self.paper, 2, states=MODE_STATES | {"selected"})
        self.assertEqual(classify(controls), BLOCKED)

    def test_duplicate_mode(self):
        self.assertEqual(classify(self.paper + (self.paper[2],)), BLOCKED)

    def test_duplicate_login(self):
        self.assertEqual(classify(self.paper + (self.paper[4],)), BLOCKED)

    def test_both_login_names(self):
        self.assertEqual(classify(self.paper + (self.live[4],)), BLOCKED)

    def test_paper_with_live_login(self):
        self.assertEqual(classify(changed(self.paper, 4, name="Log In")), BLOCKED)

    def test_live_with_paper_login(self):
        controls = changed(self.live, 4, name="Paper Log In")
        self.assertEqual(classify(controls), BLOCKED)

    def test_missing_mode(self):
        self.assertEqual(classify(self.paper[:1] + self.paper[2:]), BLOCKED)

    def test_missing_login(self):
        self.assertEqual(classify(self.paper[:4] + self.paper[5:]), BLOCKED)

    def test_wrong_mode_role(self):
        controls = changed(self.paper, 2, role="push button")
        self.assertEqual(classify(controls), BLOCKED)

    def test_wrong_login_role(self):
        controls = changed(self.paper, 4, role="text")
        self.assertEqual(classify(controls), BLOCKED)

    def test_disabled_mode(self):
        controls = changed(
            self.paper, 2, states=MODE_STATES - {"enabled"} | {"checked"}
        )
        self.assertEqual(classify(controls), BLOCKED)

    def test_partial_visibility(self):
        controls = changed(
            self.paper, 2, states=MODE_STATES - {"showing"} | {"checked"}
        )
        self.assertEqual(classify(controls), BLOCKED)

    def test_hidden_login(self):
        self.assertEqual(classify(changed(self.paper, 4, states=frozenset())), BLOCKED)

    def test_no_action(self):
        self.assertEqual(classify(changed(self.paper, 4, action=False)), BLOCKED)

    def test_unknown_toggle(self):
        extra = Control("Unknown", "toggle button", MODE_STATES)
        self.assertEqual(classify(self.paper + (extra,)), BLOCKED)

    def test_empty(self):
        self.assertEqual(classify(()), BLOCKED)


if __name__ == "__main__":
    unittest.main()
