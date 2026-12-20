"""G07-03/04: спостереження, шляхи, RAM_ONLY та наміри сеансу.

Без керування процесами, авторизації, JAB або API-запитів.
"""

from pathlib import Path
from typing import TYPE_CHECKING

from PySide6.QtCore import QEvent, QTimer, Qt
from PySide6.QtGui import QBrush, QColor, QIcon
from PySide6.QtWidgets import (
    QApplication, QComboBox, QHeaderView, QLabel, QMainWindow, QPushButton,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QHBoxLayout, QWidget,
    QAbstractItemView, QDialog, QDialogButtonBox, QFileDialog, QFormLayout,
    QLineEdit, QMenu, QMessageBox, QStyle, QSystemTrayIcon,
)


from guardian.guardian_config import Intent, save_executable_paths, windows_path
from guardian.gui_session import BROKERS, GuiSession

if TYPE_CHECKING:
    from guardian.gui_recovery import GuiRecovery, RecoveryFactory
    from guardian.gui_status_refresh import GuiStatusRefresh


TEXT = {
    'uk': {
        'mode': 'Лише спостереження — OBSERVE_ONLY',
        'note': 'PRESENT — процес наявний, а не READY. API не перевіряється.',
        'source': 'Конфігурація',
        'refresh': 'Оновити стан',
        'exit': 'Вихід',
        'tray_show': 'Відкрити Guardian',
        'tray_hide': 'Згорнути в трей',
        'tray_note': 'Згортання — у трей; Вихід — завершення Guardian.',
        'settings': 'Налаштування шляхів',
        'save': 'Зберегти',
        'cancel': 'Скасувати',
        'browse': 'Вибрати EXE',
        'path_note': 'Порожній шлях — не налаштовано. Політики не змінюються.',
        'save_error': 'Не вдалося зберегти конфігурацію',
        'columns': ('Профіль', 'Шлях EXE', 'Процес', 'PID', 'TCP Gateway',
                    'RAM_ONLY', 'Намір'),
        'credentials': 'Облікові дані',
        'selected_profile': 'Вибраний профіль',
        'username': 'Логін',
        'password': 'Пароль',
        'loaded': 'Є в RAM',
        'empty': 'Не введено',
        'session_note': 'RUN/STOP — намір сеансу, не запуск/закриття процесу. '
                        'STOP очищає credentials профілю. Recovery ще вимкнено.',
        'credential_note': 'Paper only. Дані не записуються у файл. '
                           'Вводь локально, без буфера обміну.',
        'lge_credential_note': 'Пароль LGE зберігається лише в RAM. '
                               'Вводь локально, без буфера обміну.',
        'action_error': 'Дію відхилено',
        'run': 'RUN',
        'stop': 'STOP',
        'ok': 'Спостереження успішне; запусків, авторизацій та API-запитів: 0',
        'error': 'Спостереження не виконано',
    },
    'en': {
        'mode': 'Observation only — OBSERVE_ONLY',
        'note': 'PRESENT means process present, not READY. No API handshake.',
        'source': 'Configuration',
        'refresh': 'Refresh status',
        'exit': 'Exit',
        'tray_show': 'Open Guardian',
        'tray_hide': 'Minimize to tray',
        'tray_note': 'Minimize to tray; Exit closes Guardian.',
        'settings': 'Executable paths',
        'save': 'Save',
        'cancel': 'Cancel',
        'browse': 'Select EXE',
        'path_note': 'Empty path means not configured. Policies are unchanged.',
        'save_error': 'Could not save configuration',
        'columns': ('Profile', 'EXE path', 'Process', 'PID', 'Gateway TCP',
                    'RAM_ONLY', 'Intent'),
        'credentials': 'Credentials',
        'selected_profile': 'Selected profile',
        'username': 'Username',
        'password': 'Password',
        'loaded': 'In RAM',
        'empty': 'Not entered',
        'session_note': 'RUN/STOP is session intent, not process control. '
                        'STOP clears profile credentials. Recovery is disabled.',
        'credential_note': 'Paper only. Nothing is saved to a file. '
                           'Enter locally, without using the clipboard.',
        'lge_credential_note': 'LGE password is stored in RAM only. '
                               'Enter locally, without using the clipboard.',
        'action_error': 'Action blocked',
        'run': 'RUN',
        'stop': 'STOP',
        'ok': 'Observation successful; launches, logins and API requests: 0',
        'error': 'Observation failed',
    },
}


# Кольори інформують про стан, але не замінюють його текстове позначення.
PANEL_STYLE = """
QWidget#guardianPanel { background-color: #edf4f5; }
QHeaderView::section {
    background-color: #263746; color: white; font-weight: bold;
    padding: 5px; border: 1px solid #394d5d;
}
QTableWidget {
    background-color: white; color: #203840; gridline-color: #d6e3e5;
    border: 1px solid #c4d8dc;
    selection-background-color: #a8d5f2; selection-color: #12364c;
}
QTableWidget::item:selected, QTableWidget::item:selected:!active {
    background-color: #a8d5f2; color: #12364c;
}
QLabel#selectedProfile {
    color: #174d60; font-weight: bold;
}
QPushButton {
    background-color: #ffffff; color: #234b56;
    border: 1px solid #a7c2c8; border-radius: 4px;
    padding: 4px 9px;
}
QPushButton:hover { background-color: #dcecef; }
QPushButton:pressed { background-color: #c7e0e5; }
QPushButton#runButton { background-color: #237344; color: white; }
QPushButton#runButton:hover { background-color: #1b6038; }
QPushButton#stopButton { background-color: #a33d3d; color: white; }
QPushButton#stopButton:hover { background-color: #873030; }
QPushButton:disabled, QPushButton#runButton:disabled,
QPushButton#stopButton:disabled {
    background-color: #e0e7e8; color: #65767b; border-color: #c5d1d3;
}
"""

STATE_COLORS = {
    'positive': ('#166534', '#dcfce7'),
    'neutral': ('#475569', '#edf2f6'),
    'warning': ('#92400e', '#fef3c7'),
    'error': ('#991b1b', '#fee2e2'),
}


class PathsDialog(QDialog):
    """Редагує лише шляхи EXE; credentials та RUN/STOP не зачіпає."""

    def __init__(self, parent, profiles, config_path, strings):
        super().__init__(parent)
        self.config_path = config_path
        self.strings = strings
        self.saved_paths = None
        self.setWindowTitle(strings['settings'])
        self.resize(740, 210)
        layout = QVBoxLayout(self)
        location = QLabel(str(config_path))
        location.setTextFormat(Qt.TextFormat.PlainText)
        location.setWordWrap(True)
        layout.addWidget(location)
        form = QFormLayout()
        self.edits = {}
        for name, path in profiles.items():
            row = QHBoxLayout()
            edit = QLineEdit(windows_path(path or ''))
            self.edits[name] = edit
            row.addWidget(edit, 1)
            browse = QPushButton('…')
            browse.setToolTip(strings['browse'])
            browse.clicked.connect(
                lambda _checked=False, field=edit: self.browse(field)
            )
            row.addWidget(browse)
            form.addRow(name, row)
        layout.addLayout(form)
        note = QLabel(strings['path_note'])
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox()
        save = buttons.addButton(QDialogButtonBox.StandardButton.Save)
        cancel = buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        save.setText(strings['save'])
        cancel.setText(strings['cancel'])
        buttons.accepted.connect(self.save_paths)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def browse(self, field):
        path, _ = QFileDialog.getOpenFileName(
            self, self.strings['browse'], field.text(), 'Executable (*.exe)',
        )
        if path:
            field.setText(windows_path(path))

    def save_paths(self):
        paths = {name: windows_path(edit.text().strip()) or None
                 for name, edit in self.edits.items()}
        try:
            save_executable_paths(self.config_path, paths)
        except (OSError, ValueError, TypeError, KeyError) as exc:
            QMessageBox.warning(self, self.strings['save_error'], str(exc))
            return
        self.saved_paths = paths
        self.accept()


class CredentialsDialog(QDialog):
    """Приховане введення; значення не повертаються до основного вікна."""

    def __init__(self, parent, profile, session, strings):
        super().__init__(parent)
        self.profile = profile
        self.session = session
        self.strings = strings
        self.setWindowTitle(f"{strings['credentials']} — {profile}")
        layout = QVBoxLayout(self)
        form = QFormLayout()
        self.username_edit: QLineEdit | None = None
        if profile != 'LGE':
            self.username_edit = QLineEdit()
        self.password = QLineEdit()
        for field in (self.username_edit, self.password):
            if field is None:
                continue
            field.setEchoMode(QLineEdit.EchoMode.Password)
            field.setContextMenuPolicy(Qt.ContextMenuPolicy.NoContextMenu)
            field.setDragEnabled(False)
            field.setAcceptDrops(False)
        if self.username_edit is not None:
            form.addRow(strings['username'], self.username_edit)
        form.addRow(strings['password'], self.password)
        layout.addLayout(form)
        key = 'lge_credential_note' if profile == 'LGE' else 'credential_note'
        note = QLabel(strings[key])
        note.setWordWrap(True)
        layout.addWidget(note)
        buttons = QDialogButtonBox()
        save = buttons.addButton(QDialogButtonBox.StandardButton.Save)
        cancel = buttons.addButton(QDialogButtonBox.StandardButton.Cancel)
        save.setText(strings['save'])
        cancel.setText(strings['cancel'])
        buttons.accepted.connect(self.save_credentials)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.finished.connect(self.clear_fields)

    def clear_fields(self, _result=0):
        if self.username_edit is not None:
            self.username_edit.setText('')
        self.password.setText('')

    def save_credentials(self):
        username_buffer = bytearray()
        password = bytearray()
        saved = False
        try:
            password = bytearray(self.password.text(), 'utf-8')
            if self.username_edit is None:
                self.session.put_lge_password(password)
            else:
                username_buffer = bytearray(self.username_edit.text(), 'utf-8')
                self.session.put(self.profile, username_buffer, password)
            saved = True
        except (ValueError, TypeError, RuntimeError):
            pass
        finally:
            username_buffer[:] = b'\x00' * len(username_buffer)
            password[:] = b'\x00' * len(password)
            self.clear_fields()
        if saved:
            self.accept()
        else:
            QMessageBox.warning(self, self.strings['action_error'],
                                'INVALID_CREDENTIALS_OR_PROFILE')


class GuardianWindow(QMainWindow):
    """OBSERVE_ONLY за замовчуванням; recovery лише з явною фабрикою."""

    def __init__(self, profiles, source, port, backend_factory, observer, config_path,
                 *, test_recovery_factory: 'RecoveryFactory | None' = None,
                 native_test_profile: str | None = None):
        super().__init__()
        self.profiles = {name: windows_path(path) if path is not None else None
                         for name, path in profiles.items()}
        self.source = source
        self.config_path = config_path
        self.port = port
        self.backend_factory = backend_factory
        self.observer = observer
        self.results = None
        self.error_type = None
        self.session = GuiSession()
        self.exiting = False
        if native_test_profile is not None and (
            native_test_profile not in BROKERS or test_recovery_factory is None
        ):
            raise ValueError('NATIVE_TEST_PROFILE_REQUIRED')
        self.native_test_profile = native_test_profile
        self.status_refresh: 'GuiStatusRefresh | None' = None
        if native_test_profile is not None:
            from guardian.gui_status_refresh import GuiStatusRefresh as StatusRefresh
            self.status_refresh = StatusRefresh(
                backend_factory, observer, self.profiles, port,
            )
        self.recovery: 'GuiRecovery | None' = None
        self.recovery_timer = QTimer(self)
        if test_recovery_factory is not None:
            from guardian.gui_recovery import GuiRecovery as RecoveryController
            self.recovery = RecoveryController(self.session, test_recovery_factory)
            self.recovery_timer.setInterval(500)
            self.recovery_timer.timeout.connect(self.advance_recovery)
        self.setWindowTitle('LGE Guardian — G07-06')
        self.resize(1180, 400)
        self.setMinimumSize(760, 300)
        panel = QWidget(self)
        panel.setObjectName('guardianPanel')
        panel.setStyleSheet(PANEL_STYLE)
        self.setCentralWidget(panel)
        layout = QVBoxLayout(panel)
        top = QHBoxLayout()
        self.mode_label = QLabel()
        self.mode_label.setStyleSheet(
            'color: #205c69; font-weight: bold; font-size: 16px;'
        )
        top.addWidget(self.mode_label)
        top.addStretch()
        self.language = QComboBox()
        self.language.addItem('Українська', 'uk')
        self.language.addItem('English', 'en')
        self.language.setCurrentIndex(self.language.findData('en'))
        top.addWidget(self.language)
        layout.addLayout(top)
        self.source_label = QLabel()
        self.source_label.setWordWrap(True)
        self.source_label.setTextFormat(Qt.TextFormat.PlainText)
        layout.addWidget(self.source_label)
        self.table = QTableWidget(len(self.profiles), 8 if self.recovery else 7)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.verticalHeader().setVisible(False)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.table, 1)
        self.note_label = QLabel()
        self.note_label.setWordWrap(True)
        layout.addWidget(self.note_label)
        self.session_note = QLabel()
        self.session_note.setWordWrap(True)
        layout.addWidget(self.session_note)
        controls = QHBoxLayout()
        self.credentials_button = QPushButton()
        self.run_button = QPushButton()
        self.stop_button = QPushButton()
        self.run_button.setObjectName('runButton')
        self.stop_button.setObjectName('stopButton')
        self.selected_profile_label = QLabel()
        self.selected_profile_label.setObjectName('selectedProfile')
        controls.addWidget(self.selected_profile_label)
        controls.addStretch()
        controls.addWidget(self.credentials_button)
        controls.addWidget(self.run_button)
        controls.addWidget(self.stop_button)
        layout.addLayout(controls)
        bottom = QHBoxLayout()
        self.status_label = QLabel()
        self.status_label.setWordWrap(True)
        bottom.addWidget(self.status_label, 1)
        self.settings_button = QPushButton()
        bottom.addWidget(self.settings_button)
        self.refresh_button = QPushButton()
        bottom.addWidget(self.refresh_button)
        self.exit_button = QPushButton()
        bottom.addWidget(self.exit_button)
        layout.addLayout(bottom)
        self.language.currentIndexChanged.connect(self.update_view)
        self.settings_button.clicked.connect(self.edit_paths)
        self.refresh_button.clicked.connect(self.refresh)
        self.exit_button.clicked.connect(self.exit_guardian)
        self.credentials_button.clicked.connect(self.edit_credentials)
        self.run_button.clicked.connect(self.request_run)
        self.stop_button.clicked.connect(self.request_stop)
        self.table.itemSelectionChanged.connect(self.update_controls)
        self.tray = QSystemTrayIcon(self)
        self.tray_menu = QMenu(self)
        self.tray_show = self.tray_menu.addAction('')
        self.tray_hide = self.tray_menu.addAction('')
        self.tray_menu.addSeparator()
        self.tray_exit = self.tray_menu.addAction('')
        self.setup_tray()
        self.refresh()
        self.table.selectRow(0)
        self.table.setFocus(Qt.FocusReason.OtherFocusReason)
        if self.recovery is not None:
            self.recovery_timer.start()

    def setup_tray(self):
        """Трей не володіє credentials і не змінює наміри профілів."""
        icon = QIcon(str(Path(__file__).with_name('LGE_Guardian.ico')))
        if icon.isNull():
            icon = self.style().standardIcon(QStyle.StandardPixmap.SP_ComputerIcon)
        QApplication.setWindowIcon(icon)
        self.setWindowIcon(icon)
        self.tray.setIcon(icon)
        mode = 'TEST_ONLY' if self.recovery else 'OBSERVE_ONLY'
        self.tray.setToolTip(f'LGE Guardian — {mode}')
        self.tray_show.triggered.connect(self.restore_from_tray)
        self.tray_hide.triggered.connect(self.minimize_to_tray)
        self.tray_exit.triggered.connect(self.exit_guardian)
        self.tray.setContextMenu(self.tray_menu)
        self.tray.activated.connect(self.tray_activated)
        if QSystemTrayIcon.isSystemTrayAvailable() and not icon.isNull():
            self.tray.show()

    def tray_available(self):
        return self.tray.isVisible() and QSystemTrayIcon.isSystemTrayAvailable()

    def minimize_to_tray(self):
        if self.exiting or QApplication.activeModalWidget() is not None:
            return
        if self.tray_available():
            self.hide()
        else:
            self.showMinimized()

    def restore_from_tray(self):
        if self.exiting:
            return
        if self.isMinimized() or not self.isVisible():
            self.showNormal()
        self.raise_()
        self.activateWindow()
        if QApplication.activeModalWidget() is None:
            self.table.setFocus(Qt.FocusReason.OtherFocusReason)

    def tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger,
                      QSystemTrayIcon.ActivationReason.DoubleClick):
            self.restore_from_tray()

    def changeEvent(self, event):
        super().changeEvent(event)
        if (
            event.type() == QEvent.Type.WindowStateChange
            and self.isMinimized()
            and hasattr(self, 'tray')
            and self.tray_available()
        ):
            QTimer.singleShot(0, self.hide_if_minimized)

    def hide_if_minimized(self):
        if self.isMinimized() and self.tray_available():
            self.minimize_to_tray()

    def exit_guardian(self):
        # Спочатку завершуємо відкритий модальний діалог штатним шляхом.
        if QApplication.activeModalWidget() is not None:
            self.restore_from_tray()
            return
        if self.close():
            # Приховане вікно може не викликати lastWindowClosed.
            QApplication.quit()

    def selected_profile(self):
        row = self.table.currentRow()
        names = tuple(self.profiles)
        return names[row] if 0 <= row < len(names) else None

    def broker_run_block(self, name):
        """G69 TEST_ONLY. STOP іншого профілю не гарантує виходу процесу."""
        if self.native_test_profile is None or name not in BROKERS:
            return ''
        other = 'TWS' if name == 'IB_GATEWAY' else 'IB_GATEWAY'
        rows = [row[1:3] for row in self.results or [] if row[0] == other]
        uk = self.language.currentData() == 'uk'
        if (self.session.intents[other] == Intent.RUN
                or any(state == 'PRESENT' for state, _ in rows)):
            return (f'RUN заблоковано. Спочатку зупини й закрий {other}.'
                    if uk else f'RUN blocked. Stop and close {other} first.')
        if self.error_type or rows != [('ABSENT', None)]:
            return (f'RUN заблоковано. Перевір стан {other}.'
                    if uk else f'RUN blocked. Check {other} status.')
        return ''

    def update_controls(self):
        name = self.selected_profile()
        strings = TEXT[self.language.currentData()]
        self.selected_profile_label.setText(
            f"{strings['selected_profile']}: {name or '—'}"
        )
        stopped = self.session.intents.get(name) == Intent.STOP
        idle = not self.exiting and (self.recovery is None or self.recovery.can_run)
        selected_allowed = (self.native_test_profile is None
                            or name == self.native_test_profile)
        self.credentials_button.setEnabled(
            idle and selected_allowed and name is not None and stopped
            and bool(self.profiles.get(name))
        )
        broker = self.recovery is None or name in BROKERS
        reason = self.broker_run_block(name) if idle and selected_allowed else ''
        self.run_button.setToolTip(reason)
        if reason:
            self.selected_profile_label.setText(
                f'{self.selected_profile_label.text()}   |   {reason}'
            )
        self.run_button.setEnabled(
            idle and selected_allowed and broker and stopped and not reason
            and bool(self.profiles.get(name))
        )
        self.stop_button.setEnabled(not self.exiting and name is not None)
        self.settings_button.setEnabled(
            idle and self.native_test_profile is None
            and all(
                intent == Intent.STOP for intent in self.session.intents.values()
            )
        )

    def edit_credentials(self):
        name = self.selected_profile()
        if (self.native_test_profile is not None
                and name != self.native_test_profile):
            return
        if (name is None or self.session.intents[name] != Intent.STOP
                or self.exiting or self.recovery is not None
                and not self.recovery.can_run):
            return
        language = self.language.currentData()
        if self.native_test_profile is None:
            dialog = CredentialsDialog(self, name, self.session, TEXT[language])
        else:
            # G07-05B-05G-62: тільки явно запущений Paper TEST_ONLY.
            from guardian.credentials_preview_test_only import PaperCredentialsDialog

            dialog = PaperCredentialsDialog(self, name, self.session, language)
        try:
            dialog.exec()
        finally:
            dialog.clear_fields()
            dialog.deleteLater()
        self.update_view()

    def request_run(self):
        if self.exiting or (self.native_test_profile is not None
                            and self.selected_profile() != self.native_test_profile):
            return
        if self.broker_run_block(self.selected_profile()):
            self.update_controls()
            return
        try:
            if self.recovery is None:
                self.session.request_run(self.selected_profile(), self.profiles)
            else:
                self.recovery.run(self.selected_profile(), self.profiles)
        except (ValueError, RuntimeError, TypeError, OSError, LookupError) as exc:
            strings = TEXT[self.language.currentData()]
            code = str(exc) if self.recovery is None else type(exc).__name__
            QMessageBox.warning(self, strings['action_error'], code)
        if self.status_refresh is not None:
            self.refresh()
        else:
            self.update_view()

    def request_stop(self):
        name = self.selected_profile()
        if name is not None and not self.exiting:
            if self.recovery is None:
                self.session.stop(name)
            else:
                self.recovery.stop(name)
            if self.status_refresh is not None:
                self.refresh()
            else:
                self.update_view()

    def advance_recovery(self):
        recovery = self.recovery
        if recovery is None:
            return
        previous = dict(recovery.states), recovery.can_run
        recovery.advance()
        if previous != (recovery.states, recovery.can_run):
            if self.status_refresh is not None and not self.exiting:
                self.refresh()
            else:
                self.update_view()
        if self.exiting:
            if recovery.exit_ready and self.close():
                QApplication.quit()
            return
        if self.status_refresh is not None:
            snapshot = self.status_refresh.advance()
            if snapshot is not None:
                self.results, self.error_type = snapshot
                self.update_view()

    def closeEvent(self, event):
        self.exiting = True
        if self.recovery is not None:
            self.recovery.begin_exit()
            status_closed = (
                self.status_refresh is None or self.status_refresh.close()
            )
            if not self.recovery.exit_ready or not status_closed:
                event.ignore()
                # При Exit з трея стан DRAINING/CLOSE_FAULT має бути видимим.
                if not self.isVisible() or self.isMinimized():
                    self.showNormal()
                self.update_view()
                return
            self.recovery_timer.stop()
        self.tray.hide()
        self.session.close()
        super().closeEvent(event)

    def edit_paths(self):
        if (self.exiting or self.native_test_profile is not None
                or self.recovery is not None and not self.recovery.can_run):
            return
        dialog = PathsDialog(
            self, self.profiles, self.config_path, TEXT[self.language.currentData()],
        )
        if (
            dialog.exec() == QDialog.DialogCode.Accepted
            and dialog.saved_paths is not None
        ):
            if self.profiles != dialog.saved_paths:
                self.session.reset()
            self.profiles = dict(dialog.saved_paths)
            self.source = str(self.config_path)
            self.refresh()

    def refresh(self):
        """Читає inventory та LISTEN; не створює активного адаптера."""
        if self.exiting:
            return
        self.results = None
        self.error_type = None
        if self.status_refresh is not None:
            self.status_refresh.request()
            self.update_view()
            return
        try:
            backend = self.backend_factory([p for p in self.profiles.values() if p])
            self.results = self.observer(backend, self.profiles, self.port)
        except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
            self.error_type = type(exc).__name__
        self.update_view()

    def update_view(self):
        """Зміна мови не запускає повторного спостереження."""
        strings = TEXT[self.language.currentData()]
        self.mode_label.setText(
            f'NATIVE PAPER TEST_ONLY — {self.native_test_profile}'
            if self.native_test_profile is not None else
            'Recovery — TEST_ONLY' if self.recovery else strings['mode']
        )
        self.source_label.setText(f"{strings['source']}: {self.source}")
        self.note_label.setText(strings['note'])
        self.refresh_button.setText(strings['refresh'])
        self.exit_button.setText(strings['exit'])
        self.tray_show.setText(strings['tray_show'])
        self.tray_hide.setText(strings['tray_hide'])
        self.tray_exit.setText(strings['exit'])
        self.tray_hide.setEnabled(self.tray_available())
        self.settings_button.setText(strings['settings'])
        self.credentials_button.setText(strings['credentials'])
        self.run_button.setText(strings['run'])
        self.stop_button.setText(strings['stop'])
        note = strings['session_note']
        if self.recovery is not None:
            note = ('TEST_ONLY: model I/O; STOP revokes dispatch; '
                    'DRAINING waits for worker cleanup; LGE recovery disabled.'
                    if self.language.currentData() == 'en' else
                    'TEST_ONLY: модельні I/O; STOP відкликає дозвіл; '
                    'DRAINING — завершення worker; відновлення LGE вимкнено.')
        if self.native_test_profile is not None:
            note = ('TEST_ONLY: real Paper launch/login. STOP revokes new actions; '
                    'DRAINING waits for cleanup. LGE recovery disabled. '
                    'Process/PID/TCP: auto refresh.'
                    if self.language.currentData() == 'en'
                    else 'TEST_ONLY: реальний запуск і вхід Paper. STOP забороняє '
                    'нові дії; DRAINING — завершення worker. Відновлення LGE '
                    'вимкнено. Процес/PID/TCP: автооновлення.')
        if self.tray_available():
            note += ' ' + strings['tray_note']
        self.session_note.setText(note)
        columns = strings['columns']
        if self.recovery is not None:
            columns += ('Recovery TEST_ONLY',)
        self.table.setHorizontalHeaderLabels(columns)
        results = {row[0]: row[1:] for row in self.results or []}
        for index, (name, path) in enumerate(self.profiles.items()):
            state, pid, listener = results.get(name, ('UNKNOWN', None, None))
            loaded = self.session.has_credentials(name)
            credential_status = strings['loaded' if loaded else 'empty']
            values = (name, path or 'NOT_CONFIGURED', state,
                      str(pid) if pid is not None else '—', listener or '—',
                      credential_status, self.session.intents[name].value)
            if self.recovery is not None:
                values += (self.recovery.status(name),)
            for column, value in enumerate(values):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                tone = None
                if column == 2:
                    tone = {
                        'PRESENT': 'positive', 'ABSENT': 'neutral',
                        'NOT_CONFIGURED': 'warning', 'UNKNOWN': 'warning',
                        'CONFLICT': 'error',
                    }.get(state, 'warning')
                elif column == 4 and listener is not None:
                    tone = {
                        'LISTENING_OWNED': 'positive',
                        'LISTENER_CONFLICT': 'error',
                    }.get(str(listener), 'warning')
                elif column == 5:
                    tone = 'positive' if loaded else 'neutral'
                elif column == 6:
                    tone = 'positive' if value == 'RUN' else 'neutral'
                if tone is not None:
                    foreground, background = STATE_COLORS[tone]
                    item.setForeground(QBrush(QColor(foreground)))
                    item.setBackground(QBrush(QColor(background)))
                self.table.setItem(index, column, item)
        if self.recovery is not None:
            status = ('NATIVE PAPER TEST_ONLY; REAL_LAUNCH_LOGIN; NO_BROKER_API'
                      if self.native_test_profile is not None else
                      'TEST_ONLY; NO_REAL_LAUNCH; NO_BROKER_API')
            if self.recovery.close_fault:
                status += '; EXIT_BLOCKED: CLOSE_FAULT'
            elif self.exiting and not self.recovery.exit_ready:
                status += '; EXIT_WAIT_WORKER'
            elif self.exiting and self.status_refresh is not None:
                status += '; EXIT_WAIT_STATUS'
            elif self.status_refresh is not None and self.error_type:
                status += f'; {strings["error"]}: {self.error_type}'
            self.status_label.setText(status)
        elif self.error_type:
            self.status_label.setText(f"{strings['error']}: {self.error_type}")
        else:
            self.status_label.setText(strings['ok'])
        self.update_controls()


def run_gui(profiles, source, port, backend_factory, observer, config_path, *,
            test_recovery_factory: 'RecoveryFactory | None' = None,
            native_test_profile: str | None = None):
    """Окремий явний GUI-режим, без зміни консольного режиму."""
    app = QApplication([])
    window = GuardianWindow(
        profiles, source, port, backend_factory, observer, config_path,
        test_recovery_factory=test_recovery_factory,
        native_test_profile=native_test_profile,
    )
    window.show()
    # Центруємо зовнішню рамку у робочій області основного екрана.
    screen = app.primaryScreen()
    if screen is not None:
        frame = window.frameGeometry()
        frame.moveCenter(screen.availableGeometry().center())
        window.move(frame.topLeft())
    try:
        return app.exec()
    finally:
        window.tray.hide()
        window.session.close()
