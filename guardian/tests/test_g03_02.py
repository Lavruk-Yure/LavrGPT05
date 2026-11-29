"""G03-02 TEST_ONLY: читання локальних шляхів і пасивний запуск діагностики.

Тимчасова конфігурація, fake backend та CLI без реальних застосунків,
мережевих запитів або змін Windows. Перевіряє вибір конфігурації,
перевизначення шляхів, відмову при помилках та відсутність дозволу start.
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

from guardian import LGE_Guardian
from guardian.tests.test_g03_01 import FakeBackend


class ProfileData(TypedDict, total=False):
    name: str
    executable: str
    enabled: bool
    auto_start: bool
    auto_recover: bool
    initial_intent: str


class ConfigData(TypedDict):
    schema_version: int
    profiles: list[ProfileData]


class G0302Tests(unittest.TestCase):
    """Перевіряє конфігурацію і контракт OBSERVE_ONLY."""

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "LGE_Guardian.conf"
        self.paths = {
            "IB_GATEWAY": r"E:\Apps\IB\ibgateway.exe",
            "TWS": r"E:\Apps\TWS\tws.exe",
            "LGE": r"D:\LGE\LGE.exe",
        }
        self.data: ConfigData = {
            "schema_version": 1,
            "profiles": [
                {"name": name, "executable": path} for name, path in self.paths.items()
            ],
        }
        self.write_config()

    def write_config(self):
        """Записує тестовий JSON у тимчасовому каталозі."""
        self.path.write_text(json.dumps(self.data), encoding="utf-8")

    def test_explicit_config(self):
        self.assertEqual(
            LGE_Guardian.resolve_profiles(self.path, {}),
            (self.paths, str(self.path)),
        )

    def test_default_config_and_fallback(self):
        with patch.object(LGE_Guardian, "default_config_path", return_value=self.path):
            self.assertEqual(LGE_Guardian.resolve_profiles(None, {})[0], self.paths)
            self.path.unlink()
            paths, source = LGE_Guardian.resolve_profiles(None, {})
        self.assertEqual(source, "DIAGNOSTIC_DEFAULTS")
        self.assertEqual(paths["IB_GATEWAY"], LGE_Guardian.DEFAULT_GATEWAY)
        self.assertIsNone(paths["TWS"])

    def test_frozen_path_uses_executable_directory(self):
        exe = self.path.with_name("LGE_Guardian.exe")
        with patch.object(sys, "frozen", True, create=True):
            with patch.object(sys, "executable", str(exe)):
                self.assertEqual(
                    LGE_Guardian.default_config_path(), self.path.resolve()
                )

    def test_override(self):
        custom = r"C:\Custom\ibgateway.exe"
        paths, _ = LGE_Guardian.resolve_profiles(self.path, {"IB_GATEWAY": custom})
        self.assertEqual(paths["IB_GATEWAY"], custom)
        self.assertEqual(paths["TWS"], self.paths["TWS"])

    def test_invalid_overrides(self):
        for path in (
            "ibgateway.exe",
            r"C:ibgateway.exe",
            r"C:\Jts\file.txt",
            self.paths["TWS"].lower(),
        ):
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    LGE_Guardian.resolve_profiles(self.path, {"IB_GATEWAY": path})

    def test_missing_and_corrupt_config(self):
        self.path.unlink()
        with self.assertRaises(OSError):
            LGE_Guardian.resolve_profiles(self.path, {})
        self.path.write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            LGE_Guardian.resolve_profiles(self.path, {})

    def test_missing_profile(self):
        self.data["profiles"].pop()
        self.write_config()
        with self.assertRaises(ValueError):
            LGE_Guardian.resolve_profiles(self.path, {})

    def test_observe_only_even_with_enabled_policy(self):
        profile: ProfileData = self.data["profiles"][0]
        profile["enabled"] = True
        profile["auto_start"] = True
        profile["auto_recover"] = True
        profile["initial_intent"] = "RUN"
        self.write_config()
        output = io.StringIO()
        with patch.object(
            LGE_Guardian, "WindowsBackend", return_value=FakeBackend([])
        ) as b:
            with contextlib.redirect_stdout(output):
                rc = LGE_Guardian.main(["--config", str(self.path)])
        b.assert_called_once_with(list(self.paths.values()))
        self.assertEqual(rc, 0)
        self.assertIn("G03-02 OBSERVE_PASS", output.getvalue())
        self.assertIn("real_application_launches=0", output.getvalue())

    def test_invalid_config_blocks_inventory(self):
        self.path.write_text("{", encoding="utf-8")
        with patch.object(LGE_Guardian, "WindowsBackend") as b:
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(LGE_Guardian.main(["--config", str(self.path)]), 1)
        b.assert_not_called()


if __name__ == "__main__":
    suite = unittest.defaultTestLoader.loadTestsFromTestCase(G0302Tests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    print("broker_requests=0")
    print("broker_execution_attempted=False")
    print("real_application_launches=0")
    print("G03-02 GREEN" if result.wasSuccessful() else "G03-02 RED")
    sys.exit(0 if result.wasSuccessful() else 1)
