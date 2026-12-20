"""G07-05B-05G-78-02 TEST_ONLY. Перевірка кнопок перегляду на вигаданих даних."""

import unittest

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QImage
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit

from guardian.credentials_preview_test_only import PreviewDialog


class PaintProbeDialog(PreviewDialog):
    """Рахуємо виклики справжнього малювання без запису вмісту поля."""

    def __init__(self):
        self.paint_count = 0
        self.last_painted = None
        super().__init__()

    @staticmethod
    def paint_field(field):
        PreviewDialog.paint_field(field)
        dialog = field.window()
        if isinstance(dialog, PaintProbeDialog):
            dialog.paint_count += 1
            dialog.last_painted = field


class PreviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.dialog = PaintProbeDialog()
        self.addCleanup(self.dialog.close)
        self.dialog.show()
        self.dialog.activateWindow()
        self.assertTrue(QTest.qWaitForWindowActive(self.dialog, 2000))
        self.field = self.dialog.password
        self.field.setText("Example-42")

    def hold_eye(self, button):
        # Навіть після hide, reject або невдалого assert завершуємо жест Qt.
        self.addCleanup(self.release_eye, button)
        QTest.mousePress(button, Qt.MouseButton.LeftButton)

    @staticmethod
    def release_eye(button):
        if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
            QTest.mouseRelease(button, Qt.MouseButton.LeftButton)

    def press_eye(self):
        self.hold_eye(self.dialog.password_eye)
        self.app.processEvents()
        self.assertIs(self.dialog.visible_field, self.field)

    def text_pixels(self, field, *, preview):
        # Окремий буфер для кожного кадру, без QPixmap та порівняння QImage.
        image = QImage(field.size(), QImage.Format.Format_ARGB32_Premultiplied)
        self.assertFalse(image.isNull())
        image.fill(Qt.GlobalColor.transparent)
        before = self.dialog.paint_count
        field.render(image)
        calls = self.dialog.paint_count - before
        if preview:
            self.assertGreater(calls, 0, "PREVIEW_PAINT_NOT_CALLED")
            self.assertIs(self.dialog.last_painted, field, "WRONG_FIELD_PAINTED")
        else:
            self.assertEqual(calls, 0, "PREVIEW_WHILE_MASKED")
        # Порівнюємо тільки внутрішню область, без рамки та підсвічування.
        area = field.rect().adjusted(6, 4, -6, -4)
        self.assertTrue(area.isValid())
        content = image.copy(area)
        pixels = bytes(content.constBits())
        self.assertTrue(any(pixels), "EMPTY_RENDER")
        self.assertGreater(len(set(memoryview(pixels).cast("I"))), 1, "BLANK_FIELD")
        return pixels

    def check_hold_and_release(self, button, field, expected):
        # Однаковий фокус для всіх знімків, без курсора в полі.
        button.setFocus()
        self.app.processEvents()
        self.assertTrue(self.dialog.isActiveWindow())
        self.assertTrue(button.hasFocus())
        self.assertIsNone(self.dialog.visible_field)
        masked = self.text_pixels(field, preview=False)
        self.hold_eye(button)
        self.assertIs(self.dialog.visible_field, field)
        self.assertTrue(button.isDown())
        self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Password)
        shown = self.text_pixels(field, preview=True)
        self.assertTrue(shown != masked, "PREVIEW_PIXELS_UNCHANGED")
        self.app.processEvents()
        self.assertTrue(self.dialog.isActiveWindow(), "WINDOW_DEACTIVATED")
        self.assertTrue(button.isDown(), "BUTTON_RELEASED")
        self.assertIs(self.dialog.visible_field, field)
        held = self.text_pixels(field, preview=True)
        self.assertTrue(held == shown, "PREVIEW_CHANGED_WHILE_HELD")
        QTest.mouseRelease(button, Qt.MouseButton.LeftButton)
        self.assertIsNone(self.dialog.visible_field)
        self.assertEqual(field.text(), expected)
        restored = self.text_pixels(field, preview=False)
        self.assertTrue(restored == masked, "MASK_NOT_RESTORED")

    def test_mask_and_release(self):
        self.check_hold_and_release(self.dialog.password_eye, self.field, "Example-42")

    def test_both_fields_keep_password_mode(self):
        self.press_eye()
        for field in (self.dialog.username_edit, self.field):
            self.assertEqual(field.echoMode(), QLineEdit.EchoMode.Password)
            self.assertFalse(field.dragEnabled())
            self.assertFalse(field.acceptDrops())

    def test_window_deactivation(self):
        self.press_eye()
        self.app.sendEvent(self.dialog, QEvent(QEvent.Type.WindowDeactivate))
        self.assertIsNone(self.dialog.visible_field)

    def test_hide(self):
        self.press_eye()
        self.dialog.hide()
        self.assertIsNone(self.dialog.visible_field)

    def test_cancel_clears(self):
        self.press_eye()
        self.dialog.reject()
        self.assertIsNone(self.dialog.visible_field)
        self.assertFalse(self.field.text())

    def test_no_storage(self):
        self.dialog.save_credentials()
        self.assertFalse(self.field.text())
        self.assertIsNone(self.dialog.session)

    def test_keyboard(self):
        self.dialog.password_eye.setFocus()
        QTest.keyPress(self.dialog.password_eye, Qt.Key.Key_Space)
        self.assertIs(self.dialog.visible_field, self.field)
        QTest.keyRelease(self.dialog.password_eye, Qt.Key.Key_Space)
        self.assertIsNone(self.dialog.visible_field)

    def test_login_hold_and_release(self):
        login = self.dialog.username_edit
        login.setText("DemoUser")
        self.check_hold_and_release(self.dialog.login_eye, login, "DemoUser")

    def test_login_keyboard(self):
        button = self.dialog.login_eye
        button.setFocus()
        QTest.keyPress(button, Qt.Key.Key_Space)
        self.assertIs(self.dialog.visible_field, self.dialog.username_edit)
        QTest.keyRelease(button, Qt.Key.Key_Space)
        self.assertIsNone(self.dialog.visible_field)

    def test_switch_fields_and_lose_focus(self):
        self.dialog.password_eye.setFocus()
        self.press_eye()
        button = self.dialog.login_eye
        button.setFocus()
        self.assertIsNone(self.dialog.visible_field)
        QTest.keyPress(button, Qt.Key.Key_Space)
        self.assertIs(self.dialog.visible_field, self.dialog.username_edit)
        self.app.sendEvent(self.dialog, QEvent(QEvent.Type.WindowDeactivate))
        self.assertIsNone(self.dialog.visible_field)
        QTest.keyRelease(button, Qt.Key.Key_Space)

    def test_cancel_clears_login_and_password(self):
        self.dialog.username_edit.setText("DemoUser")
        self.hold_eye(self.dialog.login_eye)
        self.dialog.reject()
        self.assertIsNone(self.dialog.visible_field)
        self.assertFalse(self.dialog.username_edit.text())
        self.assertFalse(self.field.text())

    def test_profiles_and_languages(self):
        for profile in ("IB_GATEWAY", "TWS", "LGE"):
            for language in ("uk", "en"):
                with self.subTest(profile=profile, language=language):
                    dialog = PreviewDialog(profile, language)
                    self.assertEqual(dialog.username_edit is None, profile == "LGE")
                    self.assertIsNone(dialog.visible_field)
                    self.assertEqual(len(dialog.eyes), 1 if profile == "LGE" else 2)
                    dialog.close()


if __name__ == "__main__":
    unittest.main()
