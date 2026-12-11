"""Перевірка збереження шляхів без запуску процесів або PySide6."""

from dataclasses import replace
from pathlib import Path
import tempfile
import unittest

from guardian.guardian_config import (
    Intent, load_profiles, save_executable_paths, windows_path,
)
from guardian.LGE_Guardian import resolve_profiles


class ExecutablePathTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / 'LGE_Guardian.conf'
        self.paths = {
            'IB_GATEWAY': r'C:\Jts\ibgateway\1050\ibgateway.exe',
            'TWS': r'C:\Jts\tws.exe',
            'LGE': r'D:\LGE\LGE.exe',
        }

    def test_first_save_roundtrip(self):
        mixed = dict(self.paths, TWS='C:/Jts/tws.exe', LGE=r'D:/LGE\LGE.exe')
        save_executable_paths(self.path, mixed)
        self.assertEqual(windows_path('C:/Jts/tws.exe'), self.paths['TWS'])
        self.assertEqual(
            windows_path('//server/share/App.exe'), r'\\server\share\App.exe'
        )
        self.assertEqual(resolve_profiles(self.path, {})[0], self.paths)
        for profile in load_profiles(self.path).values():
            self.assertFalse(profile.enabled)
            self.assertFalse(profile.auto_start)
            self.assertFalse(profile.auto_recover)
            self.assertEqual(profile.initial_intent, Intent.STOP)

    def test_existing_policy_preserved(self):
        example = Path(__file__).parents[1] / 'guardian.example.json'
        self.path.write_bytes(example.read_bytes())
        before = load_profiles(self.path)
        self.paths['IB_GATEWAY'] = r'E:\Apps\ibgateway.exe'
        save_executable_paths(self.path, self.paths)
        after = load_profiles(self.path)
        for name in before:
            self.assertEqual(
                after[name], replace(before[name], executable=self.paths[name])
            )

    def test_invalid_path_does_not_replace_config(self):
        save_executable_paths(self.path, self.paths)
        original = self.path.read_bytes()
        for invalid in ('tws.exe', r'C:\Jts\tws.dll', self.paths['LGE'].lower()):
            with self.subTest(invalid=invalid):
                paths = dict(self.paths, TWS=invalid)
                with self.assertRaises(ValueError):
                    save_executable_paths(self.path, paths)
                self.assertEqual(self.path.read_bytes(), original)

    def test_corrupt_config_not_overwritten(self):
        self.path.write_text('{', encoding='utf-8')
        with self.assertRaises(ValueError):
            save_executable_paths(self.path, self.paths)
        self.assertEqual(self.path.read_text(encoding='utf-8'), '{')
