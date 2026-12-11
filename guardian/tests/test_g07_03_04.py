"""G07-03/04: перевірка сеансу GUI без запуску процесів."""

import unittest

from guardian.guardian_config import Intent
from guardian.gui_session import GuiSession


class GuiSessionTests(unittest.TestCase):
    def setUp(self):
        self.session = GuiSession()
        self.addCleanup(self.session.close)
        self.paths: dict[str, str | None] = {
            "IB_GATEWAY": r"C:\Jts\ibgateway.exe",
            "TWS": r"C:\Jts\tws.exe",
            "LGE": r"D:\LGE\LGE.exe",
        }

    def put(self, profile):
        user, password = bytearray(b"fixture-user"), bytearray(b"fixture-password")
        self.session.put(profile, user, password)
        self.assertFalse(any(user))
        self.assertFalse(any(password))

    def test_session_defaults_and_credentials_isolation(self):
        self.assertTrue(all(x == Intent.STOP for x in self.session.intents.values()))
        self.put("TWS")
        self.assertTrue(self.session.store.has_credentials("TWS"))
        self.assertFalse(self.session.store.has_credentials("IB_GATEWAY"))
        with self.assertRaises(ValueError):
            self.session.request_run("IB_GATEWAY", self.paths)
        self.assertEqual(self.session.intents["IB_GATEWAY"], Intent.STOP)

    def test_run_stop_and_dependency(self):
        self.put("TWS")
        self.put("IB_GATEWAY")
        with self.assertRaises(ValueError):
            self.session.request_run("LGE", self.paths)
        self.session.request_run("TWS", self.paths)
        self.session.request_run("LGE", self.paths)
        with self.assertRaises(ValueError):
            self.session.request_run("IB_GATEWAY", self.paths)
        self.session.stop("IB_GATEWAY")
        self.assertEqual(self.session.intents["LGE"], Intent.RUN)
        self.assertFalse(self.session.store.has_credentials("IB_GATEWAY"))
        self.put("IB_GATEWAY")
        self.session.stop("TWS")
        self.assertEqual(self.session.intents["LGE"], Intent.STOP)
        self.assertFalse(self.session.store.has_credentials("TWS"))
        self.assertTrue(self.session.store.has_credentials("IB_GATEWAY"))
        self.session.request_run("IB_GATEWAY", self.paths)
        self.assertEqual(self.session.intents["IB_GATEWAY"], Intent.RUN)

    def test_invalid_input_preserves_old_and_wipes_buffers(self):
        self.put("TWS")
        for user, password in (
            (bytearray(), bytearray(b"password")),
            (bytearray(b"x" * 129), bytearray(b"password")),
            (bytearray(b"user"), bytearray("тест", "utf-8")),
        ):
            with self.assertRaises(ValueError):
                self.session.put("TWS", user, password)
            self.assertFalse(any(user))
            self.assertFalse(any(password))
            self.assertTrue(self.session.store.has_credentials("TWS"))
        self.session.request_run("TWS", self.paths)
        user, password = bytearray(b"new"), bytearray(b"new")
        with self.assertRaises(ValueError):
            self.session.put("TWS", user, password)
        self.assertFalse(any(user))
        self.assertFalse(any(password))

    def test_reset_and_close(self):
        self.put("TWS")
        self.put("IB_GATEWAY")
        self.session.request_run("TWS", self.paths)
        self.session.reset()
        self.assertTrue(all(x == Intent.STOP for x in self.session.intents.values()))
        self.assertFalse(self.session.store.has_credentials("TWS"))
        self.assertFalse(self.session.store.has_credentials("IB_GATEWAY"))
        self.put("IB_GATEWAY")
        self.session.close()
        self.assertFalse(self.session.store.has_credentials("IB_GATEWAY"))
        with self.assertRaises(ValueError):
            self.session.request_run("IB_GATEWAY", self.paths)

    def test_unconfigured_path_and_gateway_utf8(self):
        user = bytearray("тест", "utf-8")
        password = bytearray(b"fixture")
        self.session.put("IB_GATEWAY", user, password)
        self.assertFalse(any(user))
        self.assertFalse(any(password))
        paths = self.paths.copy()
        paths["IB_GATEWAY"] = None
        with self.assertRaises(ValueError):
            self.session.request_run("IB_GATEWAY", paths)
        self.assertEqual(self.session.intents["IB_GATEWAY"], Intent.STOP)
