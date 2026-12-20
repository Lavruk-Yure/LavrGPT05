"""G07-05B-05G-62 TEST_ONLY. Діалог Paper з RAM_ONLY без запуску брокера."""

import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from PySide6.QtWidgets import (
    QApplication, QDialogButtonBox, QLineEdit, QMessageBox,
)

from guardian.credentials_preview_test_only import PaperCredentialsDialog
from guardian.guardian_config import Intent
from guardian.guardian_gui import CredentialsDialog, GuardianWindow
from guardian.gui_session import GuiSession
from guardian.tests.test_g07_05b04 import PATHS


class PaperDialogTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.session = GuiSession()
        self.addCleanup(self.session.close)

    def filled(self, profile='TWS', language='uk'):
        dialog = PaperCredentialsDialog(None, profile, self.session, language)
        self.addCleanup(dialog.close)
        dialog.username_edit.setText('DemoUser')
        dialog.password.setText('Example-42')
        return dialog

    @staticmethod
    def click(dialog, action):
        dialog.findChild(QDialogButtonBox).button(action).click()

    def test_save_and_stop(self):
        for profile in ('TWS', 'IB_GATEWAY'):
            with self.subTest(profile=profile):
                dialog = self.filled(profile)
                self.click(dialog, QDialogButtonBox.StandardButton.Save)
                self.assertEqual(dialog.result(), dialog.DialogCode.Accepted)
                self.assertFalse(dialog.username_edit.text())
                self.assertFalse(dialog.password.text())
                with self.session.store.borrow(profile) as (login, password):
                    self.assertTrue(login == b'DemoUser' and password == b'Example-42')
                self.assertEqual(self.session.intents[profile], Intent.STOP)
                self.session.stop(profile)
                self.assertFalse(self.session.has_credentials(profile))

    def test_cancel_preserves_previous_credentials(self):
        self.session.put('TWS', bytearray(b'old'), bytearray(b'previous'))
        dialog = self.filled()
        self.click(dialog, QDialogButtonBox.StandardButton.Cancel)
        self.assertFalse(dialog.password.text())
        self.assertFalse(dialog.username_edit.text())
        with self.session.store.borrow('TWS') as (login, password):
            self.assertTrue(login == b'old' and password == b'previous')

    def test_validation_clears_fields(self):
        dialog = self.filled()
        dialog.password.setText('')
        with patch.object(QMessageBox, 'warning') as warning:
            dialog.save_credentials()
            warning.assert_called_once()
        self.assertFalse(self.session.has_credentials('TWS'))
        self.assertFalse(dialog.username_edit.text())
        self.assertIsNone(dialog.visible_field)

    def test_reopen_does_not_show_saved_values(self):
        self.filled().save_credentials()
        dialog = PaperCredentialsDialog(None, 'TWS', self.session, 'en')
        self.addCleanup(dialog.close)
        for field in (dialog.username_edit, dialog.password):
            self.assertFalse(field.text())
            self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Password)
        self.assertIsNone(dialog.visible_field)
        self.assertEqual(len(dialog.eyes), 2)

    def check_window(self, native):
        factory = Mock()
        with patch.object(GuardianWindow, 'refresh'), patch.object(
            GuardianWindow, 'setup_tray',
        ):
            window = GuardianWindow(
                PATHS, 'TEST_ONLY', 4002, lambda _paths: None,
                lambda *_args: [], Path('fixture.conf'),
                test_recovery_factory=factory if native else None,
                native_test_profile=native,
            )
        try:
            window.recovery_timer.stop()
            window.table.selectRow(list(PATHS).index(native or 'TWS'))
            seen = []

            def inspect_dialog(dialog):
                seen.append(type(dialog))
                dialog.reject()
                return 0

            with patch.object(CredentialsDialog, 'exec', inspect_dialog):
                window.edit_credentials()
                if native:
                    window.table.selectRow(list(PATHS).index('LGE'))
                    window.edit_credentials()
            expected = PaperCredentialsDialog if native else CredentialsDialog
            self.assertEqual(seen, [expected])
            factory.assert_not_called()
        finally:
            window.session.close()
            window.deleteLater()

    def test_paper_window(self):
        for profile in ('TWS', 'IB_GATEWAY'):
            with self.subTest(profile=profile):
                self.check_window(profile)

    def test_default_window_unchanged(self):
        self.check_window(None)


if __name__ == '__main__':
    unittest.main()
