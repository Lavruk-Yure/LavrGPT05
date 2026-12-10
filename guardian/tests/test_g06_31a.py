"""G06-31A: профільні хеші JAB; DLL і Windows API модельні."""

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from guardian import java_access_bridge as jab
from guardian.jab_paper_auth import PaperJAB
from guardian.jab_text_smoke import SmokeJAB


GATEWAY_HASH = '89796fc380935c82058b48b5d67eaa8f4218234eb89ca063546a94f837cc49d8'
TWS_HASH = 'e8095e75de0fcd53eacc55c302b37f391cd43522eb5f8876e038d72a8caf5ed5'


class JABProfileTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(tempfile.TemporaryDirectory())
        self.dll = Path(folder) / 'windowsaccessbridge-64.dll'
        self.dll.write_bytes(b'model only; not a native library')
        self.enterContext(patch.object(jab, 'os', SimpleNamespace(name='nt')))
        self.hash_fn = self.enterContext(patch.object(jab.hashlib, 'sha256'))
        self.load = self.enterContext(patch.object(jab.c, 'CDLL'))
        self.user = self.enterContext(patch.object(jab.c, 'WinDLL', create=True))

    def digest(self, value):
        self.hash_fn.return_value.hexdigest.return_value = value

    def assert_blocked(self, profile, digest):
        self.digest(digest)
        with self.assertRaisesRegex(RuntimeError, '^JAB_DLL_HASH_MISMATCH$'):
            jab.NativeJAB(self.dll, profile=profile)
        self.load.assert_not_called()
        self.user.assert_not_called()

    def test_default_gateway(self):
        self.digest(GATEWAY_HASH)
        jab.NativeJAB(self.dll)
        self.load.assert_called_once_with(str(self.dll.resolve()), winmode=0x1100)

    def test_explicit_gateway(self):
        self.digest(GATEWAY_HASH)
        jab.NativeJAB(self.dll, profile='IB_GATEWAY')
        self.load.assert_called_once()

    def test_explicit_tws(self):
        self.digest(TWS_HASH)
        jab.NativeJAB(self.dll, profile='TWS')
        self.load.assert_called_once()

    def test_gateway_hash_rejected_for_tws(self):
        self.assert_blocked('TWS', GATEWAY_HASH)

    def test_tws_hash_rejected_for_gateway(self):
        self.assert_blocked('IB_GATEWAY', TWS_HASH)

    def test_unknown_hash_rejected(self):
        for profile in ('IB_GATEWAY', 'TWS'):
            with self.subTest(profile=profile):
                self.assert_blocked(profile, '0' * 64)

    def test_unknown_profile_rejected_before_hash_or_load(self):
        for profile in ('LGE', 'tws', '', None):
            with self.subTest(profile=profile):
                with self.assertRaisesRegex(RuntimeError, '^JAB_PROFILE_UNKNOWN$'):
                    jab.NativeJAB(self.dll, profile=profile)
        self.hash_fn.assert_not_called()
        self.load.assert_not_called()
        self.user.assert_not_called()

    def test_alternating_profiles(self):
        for profile, digest in (
            ('IB_GATEWAY', GATEWAY_HASH), ('TWS', TWS_HASH),
            ('IB_GATEWAY', GATEWAY_HASH),
        ):
            self.digest(digest)
            jab.NativeJAB(self.dll, profile=profile)
        self.assertEqual(self.load.call_count, 3)
        self.assertEqual(jab.expected_dll_hash('IB_GATEWAY'), GATEWAY_HASH)
        self.assertEqual(jab.expected_dll_hash('TWS'), TWS_HASH)

    def test_paper_jab_forwards_profile(self):
        self.digest(TWS_HASH)
        PaperJAB(self.dll, profile='TWS')
        self.digest(GATEWAY_HASH)
        PaperJAB(self.dll)
        self.assertEqual(self.load.call_count, 2)

    def test_smoke_jab_forwards_profile(self):
        self.digest(TWS_HASH)
        SmokeJAB(self.dll, profile='TWS')
        self.digest(GATEWAY_HASH)
        SmokeJAB(self.dll)
        self.assertEqual(self.load.call_count, 2)

    def test_default_does_not_accept_tws(self):
        self.digest(TWS_HASH)
        with self.assertRaisesRegex(RuntimeError, '^JAB_DLL_HASH_MISMATCH$'):
            jab.NativeJAB(self.dll)
        self.load.assert_not_called()


if __name__ == '__main__':
    unittest.main()
