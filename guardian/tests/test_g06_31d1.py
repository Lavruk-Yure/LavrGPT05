"""G06-31D1: додаткові перевірки production READY Probe, Mock JAB."""

import unittest
from unittest.mock import Mock

from guardian.tests.test_g06_30b10 import FakeJAB, node
from guardian.tws_ready_probe import probe


class ProductionReadyProbeTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeJAB()
        self.counters = {"data": 0, "close": 0}

    def execute(self):
        try:
            return probe(self.api, self.api.verify, self.counters)
        finally:
            self.assertEqual(self.api.outstanding, 0)
            self.assertEqual(sum(self.counters.values()), len(self.api.clicks))

    def test_unexpected_dialog_blocks_close(self):
        self.api.dialog.name = "Other".encode("utf-16-le")
        with self.assertRaisesRegex(RuntimeError, "DIALOG_CHANGED"):
            self.execute()
        self.assertEqual(self.api.clicks, ["DATA"])
        self.assertEqual(self.counters["close"], 0)

    def test_ambiguous_close_blocks(self):
        dialog = self.api.dialog
        dialog.children += (node("push button", "Close", action=True),)
        dialog.childrenCount = len(dialog.children)
        with self.assertRaisesRegex(RuntimeError, "BUTTON_AMBIGUOUS"):
            self.execute()
        self.assertEqual(self.api.clicks, ["DATA"])

    def test_close_failure_no_retry(self):
        real_click = self.api.click

        def click(vm, ref):
            if ref.name.decode("utf-16-le") == "Close":
                self.api.click_ok = False
            return real_click(vm, ref)

        self.api.click = Mock(side_effect=click)
        with self.assertRaisesRegex(RuntimeError, "CLICK_OUTCOME_UNKNOWN"):
            self.execute()
        self.assertEqual(self.api.clicks, ["DATA", "Close"])
        self.assertEqual(self.api.windows, frozenset({1, 2}))
        self.assertEqual(self.counters["close"], 1)

    def test_ambiguous_action_blocks_data(self):
        self.api.actions = Mock(return_value=("click", "OTHER"))
        with self.assertRaisesRegex(RuntimeError, "ACTION_INVALID"):
            self.execute()
        self.assertEqual(self.api.clicks, [])

    def test_main_changed_after_close_blocks_ready(self):
        real_click = self.api.click

        def click(vm, ref):
            result = real_click(vm, ref)
            if ref.name.decode("utf-16-le") == "Close":
                self.api.main = node("frame", "", ())
            return result

        self.api.click = Mock(side_effect=click)
        with self.assertRaisesRegex(RuntimeError, "AUTHENTICATED_UI_CHANGED"):
            self.execute()
        self.assertEqual(self.api.clicks, ["DATA", "Close"])


if __name__ == "__main__":
    unittest.main()
