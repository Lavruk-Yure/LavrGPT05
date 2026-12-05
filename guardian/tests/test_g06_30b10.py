"""Модельні перевірки G06-30B10 без Windows, JAB DLL та брокера."""

import unittest
from types import SimpleNamespace

from guardian.tests.g06_30b10_native_test_only import (
    authenticated,
    primary_status,
    probe,
)


def node(role, name, children=(), action=False):
    def encode(value):
        return value.encode("utf-16-le")

    return SimpleNamespace(
        role_en_US=encode(role),
        name=encode(name),
        description=encode(""),
        states_en_US=encode("showing,visible,enabled"),
        accessibleAction=action,
        childrenCount=len(children),
        children=children,
    )


class FakeJAB:
    def __init__(
        self, status="connected", *, login=False, duplicate=False, click_ok=True
    ):
        data = node("push button", "DATA", action=True)
        children = [
            node("label", "simulated trading"),
            node("label", "Mosaic"),
            node("push button", "New Window"),
            data,
        ]
        if login:
            children.append(node("push button", "Paper Log In"))
        if duplicate:
            children.append(data)
        self.main = node("frame", "", tuple(children))
        row = node(
            "panel",
            "",
            (node("label", "Primary"), node("panel", "", (node("label", status),))),
        )
        self.dialog = node(
            "dialog", "Connections", (row, node("push button", "Close", action=True))
        )
        self.windows = frozenset({1})
        self.click_ok = click_ok
        self.clicks = []
        self.outstanding = 0

    def root(self, hwnd):
        self.outstanding += 1
        return 1, self.main if hwnd == 1 else self.dialog

    @staticmethod
    def info(_vm, ref):
        return ref

    def child(self, _vm, ref, index):
        self.outstanding += 1
        return ref.children[index]

    def release(self, _vm, _ref):
        self.outstanding -= 1

    @staticmethod
    def actions(_vm, _ref):
        return ("click",)

    def click(self, _vm, ref):
        name = ref.name.decode("utf-16-le")
        self.clicks.append(name)
        if not self.click_ok:
            return False
        if name == "DATA":
            self.windows = frozenset({1, 2})
        elif name == "Close":
            self.windows = frozenset({1})
        else:
            raise AssertionError("UNEXPECTED_ACTION")
        return True

    def verify(self, expected=None):
        if expected is not None and expected != self.windows:
            raise RuntimeError("WINDOW_CONTEXT_CHANGED")
        return self.windows


class ReadyProbeTests(unittest.TestCase):
    def execute(self, api):
        counters = {"data": 0, "close": 0}
        try:
            return probe(api, api.verify, counters)
        finally:
            self.assertEqual(api.outstanding, 0)
            self.assertEqual(sum(counters.values()), len(api.clicks))

    def test_connected_cycle(self):
        api = FakeJAB()
        self.assertEqual(self.execute(api), "connected")
        self.assertEqual(api.clicks, ["DATA", "Close"])
        self.assertEqual(api.windows, frozenset({1}))

    def test_disconnected_cycle(self):
        api = FakeJAB("disconnected")
        self.assertEqual(self.execute(api), "disconnected")
        self.assertEqual(api.clicks, ["DATA", "Close"])

    def test_login_blocks(self):
        api = FakeJAB(login=True)
        with self.assertRaisesRegex(RuntimeError, "AUTHENTICATED_UI_REQUIRED"):
            self.execute(api)
        self.assertEqual(api.clicks, [])

    def test_duplicate_data_blocks(self):
        api = FakeJAB(duplicate=True)
        with self.assertRaisesRegex(RuntimeError, "BUTTON_AMBIGUOUS"):
            self.execute(api)
        self.assertEqual(api.clicks, [])

    def test_click_failure_no_retry(self):
        api = FakeJAB(click_ok=False)
        with self.assertRaisesRegex(RuntimeError, "CLICK_OUTCOME_UNKNOWN"):
            self.execute(api)
        self.assertEqual(api.clicks, ["DATA"])

    def test_preexisting_dialog_blocks(self):
        api = FakeJAB()
        api.windows = frozenset({1, 2})
        with self.assertRaisesRegex(RuntimeError, "INITIAL_WINDOW_COUNT_INVALID"):
            self.execute(api)
        self.assertEqual(api.clicks, [])

    def test_unknown_status_blocks(self):
        api = FakeJAB("unknown")
        with self.assertRaisesRegex(RuntimeError, "PRIMARY_STATUS_AMBIGUOUS"):
            self.execute(api)
        self.assertEqual(api.clicks, ["DATA"])

    def test_other_row_does_not_count(self):
        labels = (((1, 1), "primary"), ((2, 2, 1), "connected"))
        with self.assertRaisesRegex(RuntimeError, "PRIMARY_STATUS_AMBIGUOUS"):
            primary_status(labels)

    def test_duplicate_primary_blocks(self):
        with self.assertRaisesRegex(RuntimeError, "PRIMARY_AMBIGUOUS"):
            primary_status((((1, 1), "primary"), ((2, 1), "primary")))

    def test_ambiguous_status_blocks(self):
        with self.assertRaisesRegex(RuntimeError, "PRIMARY_STATUS_AMBIGUOUS"):
            primary_status(
                (
                    ((1, 1), "primary"),
                    ((1, 2, 1), "connected"),
                    ((1, 3, 1), "disconnected"),
                )
            )

    def test_simulated_alone_not_authenticated(self):
        self.assertFalse(authenticated({"simulated trading"}))


if __name__ == "__main__":
    unittest.main()
