"""G05-13: синтетичне введення, fail-closed та очищення."""

import contextlib
import ctypes
import io
import unittest

from guardian.jab_text_smoke import TEST_VALUES, run_smoke
from guardian.java_access_bridge import CONTROLS, ContextInfo, discover

REFS = {name: idx for idx, name in enumerate(CONTROLS, 2)}


class FakeSmoke:
    def __init__(self):
        self.values = dict.fromkeys(TEST_VALUES, "")
        self.writes = []
        self.released = []
        self.paper = True
        self.fail_set: str | None = None
        self.fail_clear: str | None = None
        self.ignore_button = False

    def info(self, _vm, ref):
        info = ContextInfo()
        if ref == 1:
            info.childrenCount = len(REFS)
            return info
        name = next(key for key, value in REFS.items() if value == ref)
        states = {"showing", "visible", "enabled"}
        if name in TEST_VALUES:
            states.add("editable")
        if name == "IB API" or (name == "Paper Trading" and self.paper):
            states.add("checked")
        if name == "Live Trading" and not self.paper:
            states.add("checked")
        if name == "Paper Log In" and (
            self.ignore_button or not all(self.values.values())
        ):
            states.discard("enabled")
        for field, text in (
            ("name", name),
            ("role_en_US", CONTROLS[name]),
            ("states_en_US", ",".join(sorted(states))),
        ):
            data = text.encode("utf-16-le")
            ctypes.memmove(getattr(info, field), data, len(data))
        return info

    @staticmethod
    def child(_vm, _ref, index):
        return index + 2

    def release(self, _vm, ref):
        self.released.append(ref)

    def write_test(self, _vm, _ref, name, *, clear=False):
        self.writes.append((name, clear))
        if clear and self.fail_clear == name:
            return False
        self.values[name] = "" if clear else TEST_VALUES[name]
        return clear or self.fail_set != name


class G0513Tests(unittest.TestCase):
    @staticmethod
    def execute(api):
        with contextlib.redirect_stdout(io.StringIO()):
            run_smoke(api, 1, REFS, lambda: None, wait_seconds=0)

    def test_success_clears_both(self):
        api = FakeSmoke()
        self.execute(api)
        self.assertEqual(api.values, dict.fromkeys(TEST_VALUES, ""))
        self.assertEqual(api.writes, [
            ("Username", False), ("Password", False),
            ("Password", True), ("Username", True),
        ])

    def test_live_mode_blocks_writes(self):
        api = FakeSmoke()
        api.paper = False
        with self.assertRaisesRegex(RuntimeError, "PAPER_MODE_REQUIRED"):
            self.execute(api)
        self.assertEqual(api.writes, [])

    def test_enabled_button_blocks_writes(self):
        api = FakeSmoke()
        api.values = dict.fromkeys(TEST_VALUES, "existing")
        with self.assertRaisesRegex(RuntimeError, "LOGIN_BUTTON_ALREADY_ENABLED"):
            self.execute(api)
        self.assertEqual(api.writes, [])

    def test_failed_set_clears_attempted_fields(self):
        api = FakeSmoke()
        api.fail_set = "Password"
        with self.assertRaisesRegex(RuntimeError, "PASSWORD_SET_FAILED"):
            self.execute(api)
        self.assertFalse(any(api.values.values()))

    def test_missing_button_transition_clears(self):
        api = FakeSmoke()
        api.ignore_button = True
        with self.assertRaisesRegex(RuntimeError, "LOGIN_BUTTON_NOT_ENABLED"):
            self.execute(api)
        self.assertFalse(any(api.values.values()))

    def test_failed_clear_still_attempts_other_field(self):
        api = FakeSmoke()
        api.fail_clear = "Password"
        with self.assertRaisesRegex(RuntimeError, "MANUAL_CLEAR_REQUIRED"):
            self.execute(api)
        self.assertEqual(api.values["Username"], "")
        self.assertEqual(api.writes[-1], ("Username", True))

    def test_retained_references_live_during_callback(self):
        api = FakeSmoke()

        def callback(metadata, refs):
            self.assertEqual(set(metadata), set(CONTROLS))
            self.assertEqual(refs, REFS)
            self.assertEqual(api.released, [1])
            raise RuntimeError("CALLBACK_FAILURE")

        with self.assertRaisesRegex(RuntimeError, "CALLBACK_FAILURE"):
            discover(api, 1, 1, on_controls=callback)
        self.assertCountEqual(api.released, [1, *REFS.values()])

    def test_target_change_prevents_writes(self):
        api = FakeSmoke()

        def fail():
            raise RuntimeError("TARGET_CHANGED")

        with self.assertRaisesRegex(RuntimeError, "TARGET_CHANGED"):
            run_smoke(api, 1, REFS, fail, wait_seconds=0)
        self.assertEqual(api.writes, [])


if __name__ == "__main__":
    unittest.main()
