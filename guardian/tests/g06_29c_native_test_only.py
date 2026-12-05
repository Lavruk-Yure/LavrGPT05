"""G06-29C TEST_ONLY: RAM_ONLY + тимчасовий AuthFence + синтетичне введення.

CredentialStore перевіряє фіксовані fixtures; SmokeJAB вводить лише власні
TEST_VALUES. Реальні credentials не приймаються, submit відсутній.
"""

import argparse
import tempfile
from pathlib import Path

import guardian.java_access_bridge as jab
from guardian.auth_fence import AuthFence
from guardian.guardian_credentials import CredentialStore
from guardian.jab_ready_probe import target_windows
from guardian.jab_text_smoke import SmokeJAB, TEST_VALUES
from guardian.LGE_Guardian import DEFAULT_LGE
from guardian.native_recovery import verify_target
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.tests.g06_28_native_test_only import (
    GATEWAY, PATH, TWS_DLL_SHA256, read_form,
)
from guardian.tests.g06_29b_native_test_only import smoke
from guardian.tests.test_g06_27 import rechecked_mock_attempt
from guardian.windows_backend import WindowsBackend

PROFILE = 'TWS'


def guarded_write(store, fence, verify, writer, vm, ref, name, *, clear=False):
    """Дозволяє тільки fixtures; очищення не потребує доступу до RAM_ONLY."""
    if not fence.pending():
        raise RuntimeError('TEMP_FENCE_PENDING_REQUIRED')
    if name not in TEST_VALUES:
        raise RuntimeError('TEST_FIELD_INVALID')
    verify()
    if not clear:
        with store.borrow(PROFILE) as (user_view, password_view):
            if (user_view != TEST_VALUES['Username'].encode('utf-8')
                    or password_view != TEST_VALUES['Password'].encode('utf-8')):
                raise RuntimeError('SYNTHETIC_FIXTURE_REQUIRED')
    if not fence.pending():
        raise RuntimeError('TEMP_FENCE_PENDING_REQUIRED')
    verify()
    return writer(vm, ref, name, clear=clear)


class FencedSmokeJAB(SmokeJAB):
    """Захисна обгортка над уже перевіреним synthetic-only backend."""

    def __init__(self, dll, store, fence, verify):
        super().__init__(dll)
        self.store = store
        self.fence = fence
        self.verify = verify

    def write_test(self, vm, ref, name, *, clear=False):
        return guarded_write(
            self.store, self.fence, self.verify, super().write_test,
            vm, ref, name, clear=clear,
        )


def run():
    backend = WindowsBackend([PATH, GATEWAY, DEFAULT_LGE])
    target = jab.select_target(backend, PATH)
    guard = IdentityGuard(WindowsIdentityAPI(), PROFILE, PATH, target.pid)
    verify_target(backend, guard, PATH)
    windows = target_windows(target.pid)
    if len(windows) != 1:
        raise RuntimeError('WINDOW_COUNT_INVALID')

    def verify():
        verify_target(backend, guard, PATH)
        if target_windows(target.pid) != windows:
            raise RuntimeError('WINDOW_CONTEXT_CHANGED')
        verify_target(backend, guard, PATH)

    print('G06-29C TEST_ONLY; SYNTHETIC_ONLY; NO_SUBMIT; FENCE=TEMP_ONLY')
    print(f'PID={target.pid}; SESSION={target.session_id}', flush=True)
    with tempfile.TemporaryDirectory(prefix='lge-g06-29c-') as directory:
        folder = Path(directory)
        fence = AuthFence(folder)
        fence.provision()
        with fence, CredentialStore() as store:
            user = bytearray(TEST_VALUES['Username'], 'utf-8')
            password = bytearray(TEST_VALUES['Password'], 'utf-8')
            store.put(PROFILE, user, password)
            if any(user) or any(password) or not store.has_credentials(PROFILE):
                raise RuntimeError('RAM_FIXTURE_CONTRACT_FAILED')
            print('RAM_ONLY_FIXTURES_LOADED=True; SOURCE_BUFFERS_WIPED=True')
            previous_hash = jab.DLL_SHA256
            try:
                jab.DLL_SHA256 = TWS_DLL_SHA256
                api = FencedSmokeJAB(
                    Path(PATH).parent / 'jre/bin/windowsaccessbridge-64.dll',
                    store, fence, verify,
                )
            finally:
                jab.DLL_SHA256 = previous_hash

            def observe(hwnd):
                verify()
                if hwnd != windows[0]:
                    raise RuntimeError('WINDOW_CONTEXT_CHANGED')
                controls, fields, _ = read_form(api, hwnd)
                verify()
                return controls, fields

            attempts = 0

            def action():
                nonlocal attempts
                verify()
                if not fence.pending():
                    raise RuntimeError('TEMP_FENCE_PENDING_REQUIRED')
                attempts += 1
                print('TEMP_FENCE_PENDING_BEFORE_INPUT=True', flush=True)
                smoke(api, windows[0], verify)
                verify()

            if not rechecked_mock_attempt(
                fence, backend, guard, target_windows, observe, True, action,
            ):
                raise RuntimeError('FORM_OR_MODE_BLOCKED')
            store.clear(PROFILE)
            if store.has_credentials(PROFILE):
                raise RuntimeError('RAM_CLEAR_FAILED')
            print('RAM_ONLY_FIXTURES_CLEARED=True')
            if rechecked_mock_attempt(
                fence, backend, guard, target_windows, observe, True, action,
            ) or attempts != 1 or not fence.pending():
                raise RuntimeError('REPEAT_CONTRACT_FAILED')
            print('INPUT_CYCLES=1; REPEAT_BLOCKED=True')
        with AuthFence(folder) as reopened:
            if not reopened.pending():
                raise RuntimeError('PENDING_NOT_PERSISTED')
        print('TEMP_FENCE_PENDING=True; REOPEN_PENDING=True')
    print('AUTHORIZATION_ALLOWED=False; credential_value_reads=0')
    print('login_actions=0 broker_requests=0')
    print('G06-29C PASS; VISUAL_EMPTY_CHECK_REQUIRED')
    return 0


def main():
    parser = argparse.ArgumentParser(description='G06-29C TEST_ONLY, no login')
    parser.add_argument('--confirm-isolated-empty-paper', action='store_true')
    args = parser.parse_args()
    if not args.confirm_isolated_empty_paper:
        print('G06-29C BLOCKED; OPERATOR_CONFIRMATION_REQUIRED')
        return 2
    try:
        return run()
    except (Exception, KeyboardInterrupt) as exc:
        print(f'G06-29C BLOCKED; ERROR_TYPE={type(exc).__name__}')
        if isinstance(exc, RuntimeError) and str(exc) in {
            'FORM_OR_MODE_BLOCKED', 'TEMP_FENCE_PENDING_REQUIRED',
            'SYNTHETIC_FIXTURE_REQUIRED', 'WINDOW_CONTEXT_CHANGED',
            'MANUAL_CLEAR_REQUIRED', 'FIELD_WRITE_FAILED',
            'LOGIN_BUTTON_ALREADY_ENABLED', 'LOGIN_BUTTON_NOT_ENABLED',
            'RAM_FIXTURE_CONTRACT_FAILED', 'RAM_CLEAR_FAILED',
            'REPEAT_CONTRACT_FAILED', 'PENDING_NOT_PERSISTED',
        }:
            print(str(exc))
        print('VISUAL_CHECK_REQUIRED; NO_LOGIN; NO_RETRY')
        return 2


if __name__ == '__main__':
    raise SystemExit(main())
