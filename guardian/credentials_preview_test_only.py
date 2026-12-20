"""G07-05B-05G-62 TEST_ONLY. Діалог Paper та ізольований перегляд без збереження."""

from PySide6.QtCore import QEvent, QRectF, Qt
from PySide6.QtGui import QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QDialogButtonBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QStyle,
    QStyleOptionFrame,
    QToolButton,
)

from guardian.guardian_gui import TEXT, CredentialsDialog

PREVIEW_STYLE = """
QDialog#credentialsPreview { background: #edf4f5; }
QLabel { color: #174d60; font-weight: bold; }
QLabel#notice { color: #375965; font-weight: normal; padding: 3px 0; }
QLineEdit {
    color: #203840; background: white; border: 1px solid #a7c2c8;
    border-radius: 4px; padding: 0 5px; min-height: 28px;
    selection-background-color: #a8d5f2; selection-color: #12364c;
}
QLineEdit:focus { border: 1px solid #16768e; }
QToolButton, QPushButton {
    color: #174d60; background: white; border: 1px solid #a7c2c8;
    border-radius: 4px;
}
QPushButton { padding: 5px 14px; }
QToolButton { background: #dcecef; }
QToolButton:hover, QPushButton:hover { background: #c7e4eb; }
QToolButton:focus, QPushButton:focus { border: 1px solid #16768e; }
QToolButton:pressed { background: #ffdda1; border: 1px solid #b26b08; }
QPushButton:pressed { background: #b5d7df; }
"""


def eye_icon(color):
    image = QPixmap(24, 24)
    image.fill(Qt.GlobalColor.transparent)
    with QPainter(image) as painter:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(color, 1.7))
        eye = QPainterPath()
        eye.moveTo(2, 12)
        eye.cubicTo(7, 3, 17, 3, 22, 12)
        eye.cubicTo(17, 21, 7, 21, 2, 12)
        painter.drawPath(eye)
        painter.drawEllipse(QRectF(9, 9, 6, 6))
    return QIcon(image)


class PaperCredentialsDialog(CredentialsDialog):
    """Показуємо одне поле під час утримання, не змінюючи режим QLineEdit."""

    def __init__(self, parent, profile, session, language):
        super().__init__(parent, profile, session, TEXT[language])
        self.setWindowTitle(f"TEST_ONLY — {self.windowTitle()}")
        self.setMinimumWidth(450)
        self.visible_field: QLineEdit | None = None
        self.eyes: dict[QToolButton, QLineEdit] = {}
        form = self.findChild(QFormLayout)
        self.login_eye = None
        if self.username_edit is not None:
            self.login_eye = self.add_eye(
                form,
                self.username_edit,
                (
                    "Утримуй, щоб побачити логін"
                    if language == "uk"
                    else "Hold to show username"
                ),
            )
        self.password_eye = self.add_eye(
            form,
            self.password,
            (
                "Утримуй, щоб побачити пароль"
                if language == "uk"
                else "Hold to show password"
            ),
        )
        if self.login_eye is not None:
            self.setTabOrder(self.username_edit, self.login_eye)
            self.setTabOrder(self.login_eye, self.password)
        self.setTabOrder(self.password, self.password_eye)
        notice = self.findChildren(QLabel)[-1]
        notice.setObjectName("notice")
        self.setObjectName("credentialsPreview")
        self.setStyleSheet(PREVIEW_STYLE)
        self.layout().setContentsMargins(16, 14, 16, 12)
        self.layout().setSpacing(9)
        form.setVerticalSpacing(8)
        form.setHorizontalSpacing(12)
        form.setLabelAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter
        )
        self.finished.connect(self.mask_fields)
        self.installEventFilter(self)

    def add_eye(self, form, field, hint):
        button = QToolButton(self)
        button.setToolTip(hint)
        button.setAccessibleName(hint)
        button.setIcon(eye_icon(QColor("#174d60")))
        button.setFixedSize(36, 30)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        row, role = form.getWidgetPosition(field)
        form.removeWidget(field)
        line = QHBoxLayout()
        line.setSpacing(5)
        line.addWidget(field, 1)
        line.addWidget(button)
        form.setLayout(row, role, line)
        self.eyes[button] = field
        button.pressed.connect(self.reveal_field)
        button.released.connect(self.mask_fields)
        button.installEventFilter(self)
        field.installEventFilter(self)
        return button

    def clear_fields(self, _result=0):
        self.mask_fields()
        super().clear_fields(_result)

    def reveal_field(self):
        self.mask_fields()
        button = self.sender()
        if (
            isinstance(button, QToolButton)
            and button in self.eyes
            and self.isActiveWindow()
            and button.isDown()
        ):
            self.visible_field = self.eyes[button]
            self.visible_field.update()

    def mask_fields(self):
        field = self.visible_field
        self.visible_field = None
        if field is not None:
            field.update()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (
            QEvent.Type.Hide,
            QEvent.Type.WindowDeactivate,
            QEvent.Type.Close,
            QEvent.Type.UngrabMouse,
        ) or (
            watched in self.eyes and kind in (QEvent.Type.FocusOut, QEvent.Type.Leave)
        ):
            self.mask_fields()
        if (
            kind == QEvent.Type.Paint
            and watched is self.visible_field
            and self.isActiveWindow()
            and any(
                button.isDown() and field is watched
                for button, field in self.eyes.items()
            )
        ):
            self.paint_field(watched)
            return True
        return super().eventFilter(watched, event)

    @staticmethod
    def paint_field(field):
        # Малюємо лише на екрані. Режим Password залишається увімкненим.
        style = field.style()
        option = QStyleOptionFrame()
        option.initFrom(field)
        option.lineWidth = style.pixelMetric(QStyle.PixelMetric.PM_DefaultFrameWidth)
        with QPainter(field) as painter:
            style.drawPrimitive(
                QStyle.PrimitiveElement.PE_PanelLineEdit,
                option,
                painter,
                field,
            )
            area = style.subElementRect(
                QStyle.SubElement.SE_LineEditContents,
                option,
                field,
            ).adjusted(2, 0, -2, 0)
            painter.setClipRect(area)
            painter.setPen(field.palette().text().color())
            painter.drawText(
                area,
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                field.text(),
            )


class PreviewDialog(PaperCredentialsDialog):
    """Окреме демонстраційне вікно без доступу до сеансу Guardian."""

    def __init__(self, profile="TWS", language="uk"):
        super().__init__(None, profile, None, language)
        notice = self.findChild(QLabel, "notice")
        notice.setText(
            "TEST_ONLY · Вводь лише вигадані дані. Збереження вимкнено."
            if language == "uk"
            else "TEST_ONLY · Use fictitious data only. Saving is disabled."
        )
        buttons = self.findChild(QDialogButtonBox)
        buttons.button(QDialogButtonBox.StandardButton.Save).hide()

    def save_credentials(self):
        """У тестовому вікні дані не передаються у сховище."""
        self.reject()


if __name__ == "__main__":
    app = QApplication([])
    window = PreviewDialog()
    window.exec()
