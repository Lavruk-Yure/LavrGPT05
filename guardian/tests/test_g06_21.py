"""G06-21 TEST_ONLY: регресія критерію G06-20A/B/C."""

import unittest

from guardian.tests.test_g06_16 import form
from guardian.tws_form import (
    BLOCKED, FORM_CANDIDATE, LIVE, PAPER, check_form,
)


class FormRecognitionTests(unittest.TestCase):
    def setUp(self):
        self.paper = form(PAPER)
        self.live = form(LIVE)
        self.fields = (('text', True), ('password text', True))

    def test_paper_valid(self):
        self.assertEqual(check_form(self.paper, self.fields), FORM_CANDIDATE)

    def test_live_blocked(self):
        self.assertEqual(check_form(self.live, self.fields), BLOCKED)

    def test_no_username(self):
        self.assertEqual(check_form(self.paper, self.fields[1:]), BLOCKED)

    def test_no_password(self):
        self.assertEqual(check_form(self.paper, self.fields[:1]), BLOCKED)

    def test_duplicate_username(self):
        self.assertEqual(check_form(self.paper, self.fields + self.fields[:1]), BLOCKED)

    def test_duplicate_password(self):
        self.assertEqual(check_form(self.paper, self.fields + self.fields[1:]), BLOCKED)

    def test_invalid_username(self):
        fields = (('text', False), self.fields[1])
        self.assertEqual(check_form(self.paper, fields), BLOCKED)

    def test_invalid_password(self):
        fields = (self.fields[0], ('password text', False))
        self.assertEqual(check_form(self.paper, fields), BLOCKED)

    def test_extra_field(self):
        fields = self.fields + (('unknown', True),)
        self.assertEqual(check_form(self.paper, fields), BLOCKED)

    def test_no_login(self):
        controls = self.paper[:4] + self.paper[5:]
        self.assertEqual(check_form(controls, self.fields), BLOCKED)

    def test_reversed_order(self):
        self.assertEqual(
            check_form(self.paper[::-1], self.fields[::-1]), FORM_CANDIDATE
        )


if __name__ == '__main__':
    unittest.main()
