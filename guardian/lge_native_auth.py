"""G07-05A-05: ізольоване приймання штатного входу LGE.

Без запуску LGE, broker API, зміни конфігурації або підключення до GUI
Guardian. Реальний Submit лише за явним дозволом та окремим AuthFence.
"""

import argparse
import codecs
import ntpath
import os
import sys
import time
from pathlib import Path
from typing import NamedTuple

from guardian.auth_fence import AuthFence
from guardian.guardian_credentials import LgePasswordStore
from guardian.jab_paper_auth import read_secret
from guardian.LGE_Guardian import DEFAULT_GATEWAY, resolve_profiles
from guardian.lge_process_group import LgeGroupGuard, window_owner_pid
from guardian.windows_backend import WindowsBackend

LOGIN = 'QApplication.LoginWindow'
MAIN = 'QApplication.MainAppWindow'
PANEL = LOGIN + '.centralwidget.rightPanel.'


class Form(NamedTuple):
    hwnd: int
    root_id: tuple
    field_id: tuple
    button_id: tuple


class LgeUIA:
    """COM UIA на окремому консольному потоці, без читання Value або Text."""

    def __init__(self, guard):
        if os.name != 'nt':
            raise RuntimeError('WINDOWS_REQUIRED')
        # У цьому режимі немає Qt event loop або UI самого клієнта.
        sys.coinit_flags = 0  # MTA до першого імпорту comtypes
        import comtypes.client
        self.types = comtypes.client.GetModule('UIAutomationCore.dll')
        self.uia = comtypes.client.CreateObject(
            '{ff48dba4-60ef-4201-aa87-54103eef594e}',
            interface=self.types.IUIAutomation,
        )
        self.guard = guard

    def root_diagnostic(self, hwnd, root, pid):
        """Метадані вікна, без Name, Value, Text або даних контролів."""
        expected = self.guard.child.target.pid
        # Спочатку друкуємо PID, навіть якщо наступний COM-виклик зависне.
        print(f'UIA_ROOT_DIAG; HWND={hwnd}; EXPECTED_GUI_PID={expected}; '
              f'UIA_ROOT_PID={pid}', flush=True)
        # noinspection PyBroadException
        try:
            owner = window_owner_pid(hwnd)
        except Exception:  # noqa: діагностика не підміняє первинний збій
            owner = 'UNAVAILABLE'
        print(f'HWND_OWNER_PID={owner}', flush=True)
        for label, attribute in (
            ('UIA_NATIVE_HWND', 'CurrentNativeWindowHandle'),
            ('UIA_ROOT_CLASS', 'CurrentClassName'),
            ('UIA_ROOT_AUTOMATION_ID', 'CurrentAutomationId'),
        ):
            # noinspection PyBroadException
            try:
                value = getattr(root, attribute)
                # Не виводимо довільні UI-дані стороннього процесу.
                if isinstance(value, str):
                    known = {LOGIN, MAIN, 'LoginWindow', 'MainAppWindow',
                             'Qt5152QWindowIcon', 'Qt6QWindowIcon', ''}
                    value = ascii(value) if value in known else 'OTHER'
                elif not isinstance(value, int):
                    value = 'UNAVAILABLE'
            except Exception:  # noqa
                value = 'UNAVAILABLE'
            print(f'{label}={value}', flush=True)
        return owner

    def root(self, *, diagnostic=False):
        hwnd = self.guard.window()
        root = self.uia.ElementFromHandle(hwnd)
        if not root:
            raise RuntimeError('UIA_ROOT_NOT_READY')
        pid = root.CurrentProcessId
        if pid != self.guard.child.target.pid:
            owner = self.root_diagnostic(hwnd, root, pid)
            # HWND міг зникнути між вибором вікна та ElementFromHandle.
            # Лише подвійний нуль допускає нове спостереження після Submit.
            if pid == 0 and owner == 0:
                self.guard.verify()
                print('UIA_STALE_HWND; OBSERVATION_NOT_READY', flush=True)
                raise RuntimeError('UIA_ROOT_NOT_READY')
            raise RuntimeError('UIA_ROOT_INVALID')
        if diagnostic:
            self.root_diagnostic(hwnd, root, pid)
        if self.guard.window() != hwnd:
            raise RuntimeError('LGE_WINDOW_CHANGED')
        if (root.CurrentControlType != self.types.UIA_WindowControlTypeId
                or root.CurrentIsOffscreen):
            raise RuntimeError('UIA_ROOT_NOT_READY')
        return hwnd, root

    @staticmethod
    def runtime_id(element):
        value = tuple(element.GetRuntimeId())
        if not value:
            raise RuntimeError('UIA_RUNTIME_ID_MISSING')
        return value

    def find(self, root, suffix, role, class_name, password=False):
        condition = self.uia.CreatePropertyCondition(
            self.types.UIA_AutomationIdPropertyId, PANEL + suffix,
        )
        found = root.FindAll(self.types.TreeScope_Descendants, condition)
        if not found or found.Length != 1:
            raise RuntimeError('UIA_CONTROL_AMBIGUOUS')
        element = found.GetElement(0)
        if (not element or element.CurrentAutomationId != PANEL + suffix
                or element.CurrentClassName != class_name
                or element.CurrentControlType != role
                or element.CurrentProcessId != self.guard.child.target.pid
                or not element.CurrentIsEnabled or element.CurrentIsOffscreen
                or bool(element.CurrentIsPassword) != password):
            raise RuntimeError('UIA_CONTROL_INVALID')
        return element

    def login_form(self):
        hwnd, root = self.root()
        if (root.CurrentAutomationId != LOGIN
                or root.CurrentClassName != 'LoginWindow'
                or not root.CurrentIsEnabled):
            raise RuntimeError('LGE_LOGIN_REQUIRED')
        field = self.find(root, 'lineEdit', self.types.UIA_EditControlTypeId,
                          'QLineEdit', password=True)
        button = self.find(root, 'btnLogin', self.types.UIA_ButtonControlTypeId,
                           'QPushButton')
        self.find(root, 'btnExit', self.types.UIA_ButtonControlTypeId, 'QPushButton')
        value = field.GetCurrentPattern(self.types.UIA_ValuePatternId).QueryInterface(
            self.types.IUIAutomationValuePattern,
        )
        invoke = button.GetCurrentPattern(
            self.types.UIA_InvokePatternId,
        ).QueryInterface(self.types.IUIAutomationInvokePattern)
        if not value or value.CurrentIsReadOnly or not invoke:
            raise RuntimeError('UIA_PATTERN_INVALID')
        form = Form(hwnd, self.runtime_id(root), self.runtime_id(field),
                    self.runtime_id(button))
        if self.guard.window() != hwnd:
            raise RuntimeError('LGE_WINDOW_CHANGED')
        return form, value, invoke

    def signature(self):
        return self.login_form()[0]

    def set_password(self, expected, store, fence):
        form, value, _ = self.login_form()
        if form != expected or not fence.pending():
            raise RuntimeError('LGE_FORM_OR_FENCE_CHANGED')
        if self.guard.window() != expected.hwnd:
            raise RuntimeError('LGE_WINDOW_CHANGED')
        with store.borrow() as view:
            # COM потребує рядок; незмінні Python/COM копії не можна затерти.
            value.SetValue(codecs.decode(view, 'utf-8'))

    def clear_password(self, expected, fence):
        form, value, _ = self.login_form()
        if form != expected or not fence.pending():
            raise RuntimeError('LGE_FORM_OR_FENCE_CHANGED')
        if self.guard.window() != expected.hwnd:
            raise RuntimeError('LGE_WINDOW_CHANGED')
        value.SetValue('')

    def submit(self, expected, fence):
        form, _, invoke = self.login_form()
        if form != expected or not fence.pending():
            raise RuntimeError('LGE_FORM_OR_FENCE_CHANGED')
        if self.guard.window() != expected.hwnd:
            raise RuntimeError('LGE_WINDOW_CHANGED')
        invoke.Invoke()

    def authenticated_window(self):
        """Підтверджує тільки UI, не готовність брокера або стратегії."""
        hwnd, root = self.root()
        if (root.CurrentAutomationId == MAIN
                and root.CurrentClassName == 'MainAppWindow'):
            return hwnd, self.runtime_id(root)
        return None


def observe_after_submit(ui, guard):
    """Повторювати лише спостереження, не введення пароля або Submit."""
    guard.verify()
    try:
        observed = ui.authenticated_window()
    except RuntimeError as exc:
        if str(exc) not in {
            'LGE_WINDOW_AMBIGUOUS', 'LGE_WINDOW_CHANGED', 'UIA_ROOT_NOT_READY',
        }:
            raise
        observed = None
    guard.verify()
    return observed


def authorize_once(ui, guard, store, fence, *, permitted: object = False,
                   clock=time.monotonic, pause=time.sleep):
    """Один Submit. У разі невизначеності PENDING не знімається."""
    if permitted is not True or not store.has_password() or fence.pending():
        raise RuntimeError('LGE_AUTH_NOT_PERMITTED')
    guard.verify()
    form = ui.signature()
    if ui.signature() != form:
        raise RuntimeError('LGE_FORM_CHANGED')
    guard.verify()
    fence.arm()
    fence.claim_submission()
    input_attempted = False
    submit_attempted = False
    try:
        input_attempted = True
        ui.set_password(form, store, fence)
        if ui.signature() != form or ui.signature() != form:
            raise RuntimeError('LGE_FORM_CHANGED')
        guard.verify()
        if not fence.pending():
            raise RuntimeError('FENCE_PENDING_REQUIRED')
        submit_attempted = True
        print('LGE_SUBMIT_ATTEMPTED=1', flush=True)
        ui.submit(form, fence)
        deadline = clock() + 45
        while clock() < deadline:
            # Обидва спостереження допускають перехідний стан UIA.
            observed = observe_after_submit(ui, guard)
            if observed is not None and observed[0] != form.hwnd:
                pause(0.25)
                if clock() >= deadline:
                    break
                confirmed = observe_after_submit(ui, guard)
                if confirmed == observed and clock() < deadline:
                    fence.resolve_ready()
                    return
            pause(0.5)
        raise RuntimeError('LGE_AUTH_OUTCOME_UNKNOWN')
    finally:
        # Після Invoke не торкаємось UI: наслідок може бути невизначеним.
        if input_attempted and not submit_attempted:
            # Збій COM під час очищення не має підмінити первинну помилку.
            # noinspection PyBroadException
            try:
                ui.clear_password(form, fence)
            except Exception:  # noqa
                print('PASSWORD_CLEAR_UNCONFIRMED; CHECK_UI', flush=True)


def fence_directory():
    base = os.environ.get('LOCALAPPDATA')
    if not base or not Path(base).is_absolute():
        raise RuntimeError('LOCAL_STATE_PATH_REQUIRED')
    return Path(base) / 'LGEGuardian' / 'LGELogin'


def provision():
    directory = fence_directory()
    directory.mkdir(parents=True, exist_ok=False)
    AuthFence(directory).provision()
    print('LGE_FENCE_PROVISIONED; NO_SUBMIT')


def run(args):
    if os.name != 'nt' or getattr(sys, 'frozen', False):
        raise RuntimeError('WINDOWS_PYTHON_REQUIRED')
    if args.provision_fence:
        provision()
        return
    profiles, _ = resolve_profiles(args.config, {'LGE': args.lge_path})
    path = profiles['LGE']
    if not path or ntpath.basename(path).casefold() != 'lge.exe':
        raise RuntimeError('LGE_PATH_INVALID')
    paths = [p for p in profiles.values() if p]
    backend = WindowsBackend([*paths, DEFAULT_GATEWAY, r'C:\Jts\tws.exe'])
    guard = LgeGroupGuard(backend, path, isolated=True)
    ui = LgeUIA(guard)
    print(f'GROUP_OK; PARENT_PID={guard.parent.target.pid}; '
          f'GUI_PID={guard.child.target.pid}')
    if args.diagnose_root:
        ui.root(diagnostic=True)
        print('G07-05A-12 DIAGNOSTIC_PASS; NO_CREDENTIALS; NO_SUBMIT')
        return
    if not args.confirm_isolated_lge_login:
        if ui.authenticated_window() is not None:
            print('OBSERVATION=AUTHENTICATED_UI; NO_SUBMIT')
        else:
            ui.signature()
            print('OBSERVATION=LOGIN; VALUE_PATTERN=True; INVOKE_PATTERN=True')
        print('G07-05A-05 PREFLIGHT_PASS; NO_CREDENTIALS; NO_SUBMIT')
        return
    if not sys.stdin.isatty():
        raise RuntimeError('CONSOLE_REQUIRED')
    if not Path(path).with_name('LGE.conf').is_file():
        raise RuntimeError('EXISTING_LGE_CONF_REQUIRED')
    # Перевіряємо форму до отримання секрету. Оператор підтверджує порожнє поле.
    with AuthFence(fence_directory()) as fence:
        if fence.pending():
            raise RuntimeError('INHERITED_PENDING_OPERATOR_REQUIRED')
        initial = ui.signature()
        store = LgePasswordStore()
        try:
            store.put(read_secret('LGE password (hidden): '))
            if ui.signature() != initial:
                raise RuntimeError('LGE_FORM_CHANGED')
            authorize_once(ui, guard, store, fence, permitted=True)
        finally:
            store.close()
        print('AUTHENTICATED_UI=True; FENCE_PENDING=False; RAM_STORE_CLEARED=True')
        print('G07-05A-05 PASS; SUBMITS=1; BROKER_READY=UNVERIFIED')


def main(argv=None):
    parser = argparse.ArgumentParser(description='G07-05A-05 LGE login acceptance')
    parser.add_argument('--config', type=Path)
    parser.add_argument('--lge-path')
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--provision-fence', action='store_true')
    modes.add_argument('--diagnose-root', action='store_true')
    modes.add_argument('--confirm-isolated-lge-login', action='store_true')
    args = parser.parse_args(argv)
    try:
        run(args)
        return 0
    # noinspection PyBroadException
    except (Exception, KeyboardInterrupt) as exc:
        # Не друкуємо COM exception, аргументи, UI-текст або секрети.
        code = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        if code not in {
            'WINDOWS_PYTHON_REQUIRED', 'LGE_PATH_INVALID', 'CONSOLE_REQUIRED',
            'EXISTING_LGE_CONF_REQUIRED', 'ISOLATION_REQUIRED',
            'INHERITED_PENDING_OPERATOR_REQUIRED', 'LGE_GROUP_INVALID',
            'LGE_PARENT_LINK_INVALID', 'LGE_WINDOW_AMBIGUOUS',
            'LGE_LOGIN_REQUIRED', 'UIA_ROOT_INVALID', 'UIA_ROOT_NOT_READY',
            'UIA_CONTROL_INVALID',
            'UIA_CONTROL_AMBIGUOUS', 'UIA_PATTERN_INVALID',
            'LGE_AUTH_OUTCOME_UNKNOWN', 'LGE_FORM_CHANGED',
            'FENCE_UNAVAILABLE', 'LGE_FORM_OR_FENCE_CHANGED',
        }:
            code = type(exc).__name__
        print(f'G07-05A-05 BLOCKED; CODE={code}; CHECK_UI; NO_RETRY')
        print('DO_NOT_DELETE_FENCE')
        return 2
    finally:
        print('guardian_broker_requests=0; launch_actions=0')


if __name__ == '__main__':
    raise SystemExit(main())
