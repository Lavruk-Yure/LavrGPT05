"""G07-05B-05G-04 TEST_ONLY: операторське відновлення TWS AuthFence.

Тільки спостереження вже відкритого Paper-вікна. Без Submit, credentials,
запуску/зупинки процесів або перевірки з'єднання з брокером.
"""

import argparse
import ntpath
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from guardian.auth_fence import AuthFence
from guardian.jab_paper_auth import PaperJAB
from guardian.jab_ready_probe import target_windows
from guardian.LGE_Guardian import DEFAULT_GATEWAY, DEFAULT_LGE, resolve_profiles
from guardian.native_recovery import verify_target
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.tws_active_recovery import fence_path
from guardian.tws_native_recovery import PROFILE
from guardian import tws_ready_probe as ready
from guardian.windows_backend import WindowsBackend


class TwsPaperSnapshot:
    """Доказ незмінності процесу й одного авторизованого Paper HWND."""

    def __init__(self, backend, guard, path, bridge, *, windows=target_windows):
        self.backend = backend
        self.guard = guard
        self.path = path
        self.bridge = bridge
        self.windows = windows

    def verify(self):
        if (self.guard.profile != PROFILE
                or self.guard.owner_pid != os.getpid()
                or self.backend.session_provider() != self.backend.session_id):
            raise RuntimeError('TWS_CONTEXT_DENIED')
        return verify_target(self.backend, self.guard, self.path)

    def __call__(self):
        target = self.verify()
        before = self.windows(target.pid)
        if len(before) != 1:
            raise RuntimeError('WINDOW_COUNT_INVALID')
        hwnd = before[0]
        # scan читає лише метадані. References звільняються; click не викликаємо.
        with ready.scan(self.bridge, hwnd, 'data') as (_, _refs, markers, _labels):
            if not ready.authenticated(markers):
                raise RuntimeError('AUTHENTICATED_PAPER_REQUIRED')
        if self.verify() != target or self.windows(target.pid) != before:
            raise RuntimeError('AUTHENTICATED_UI_CHANGED')
        if self.verify() != target:
            raise RuntimeError('IDENTITY_CHANGED')
        return target, hwnd


class TwsOperatorFence(AuthFence):
    """Операторський шлях лише для успадкованого TWS PENDING."""

    def __init__(self):
        super().__init__(fence_path().parent)

    def require_inherited_pending(self):
        if (self.path != fence_path() or self._armed_here
                or not self.pending()):
            raise RuntimeError('INHERITED_TWS_PENDING_REQUIRED')

    def archive_pending(self):
        self.require_inherited_pending()
        connection = self._db()
        archive = self.path.with_name(f'auth_fence.pending.{uuid4().hex}.sqlite3')
        with archive.open('xb'):
            pass
        with closing(sqlite3.connect(archive.as_uri() + '?mode=rw',
                                     uri=True)) as copy:
            copy.execute('PRAGMA synchronous=EXTRA')
            connection.backup(copy)
            if (copy.execute('PRAGMA integrity_check').fetchall() != [('ok',)]
                    or copy.execute('PRAGMA user_version').fetchone() != (1,)
                    or copy.execute('SELECT id, pending FROM fence').fetchall()
                    != [(1, 1)]):
                raise RuntimeError('PENDING_ARCHIVE_INVALID')
        with archive.open('r+b') as stream:
            os.fsync(stream.fileno())
        return archive

    def recover(self, proof, *, confirm, pause=time.sleep):
        self.require_inherited_pending()
        initial = proof()
        if initial is None:
            raise RuntimeError('AUTHENTICATED_PAPER_REQUIRED')
        pause(0.5)
        if proof() != initial:
            raise RuntimeError('AUTHENTICATED_UI_CHANGED')
        if confirm() is not True:
            raise RuntimeError('OPERATOR_CONFIRMATION_REQUIRED')
        if proof() != initial:
            raise RuntimeError('AUTHENTICATED_UI_CHANGED')
        archive = self.archive_pending()
        print(f'PENDING_ARCHIVE={archive.name}', flush=True)
        if proof() != initial:
            raise RuntimeError('AUTHENTICATED_UI_CHANGED')
        self.require_inherited_pending()
        connection = self._db()
        with connection:
            cursor = connection.execute(
                'UPDATE fence SET pending=0 WHERE id=1 AND pending=1'
            )
            if cursor.rowcount != 1:
                raise RuntimeError('FENCE_TRANSITION_FAILED')
        if self.pending():
            raise RuntimeError('FENCE_TRANSITION_FAILED')
        return archive


def run(args):
    if os.name != 'nt' or getattr(sys, 'frozen', False):
        raise RuntimeError('WINDOWS_PYTHON_REQUIRED')
    if not args.confirm_authenticated_tws or not sys.stdin.isatty():
        raise RuntimeError('OPERATOR_CONFIRMATION_REQUIRED')
    if args.pid <= 0:
        raise RuntimeError('OPERATOR_PID_MISMATCH')
    profiles, _ = resolve_profiles(args.config, {})
    path = profiles[PROFILE]
    if not path or ntpath.basename(path).casefold() != 'tws.exe':
        raise RuntimeError('TWS_PATH_INVALID')
    paths = [entry for entry in profiles.values() if entry]
    # В ізольованій процедурі не допускаємо Gateway, LGE або другий TWS.
    backend = WindowsBackend([
        *paths, DEFAULT_GATEWAY, DEFAULT_LGE, r'C:\Jts\tws.exe',
    ])
    with TwsOperatorFence() as fence:
        fence.require_inherited_pending()
        guard = IdentityGuard(WindowsIdentityAPI(), PROFILE, path, args.pid)
        target = verify_target(backend, guard, path)
        if target.pid != args.pid:
            raise RuntimeError('OPERATOR_PID_MISMATCH')
        dll = Path(path).parent / 'jre/bin/windowsaccessbridge-64.dll'
        bridge = PaperJAB(dll, profile=PROFILE)
        proof = TwsPaperSnapshot(backend, guard, path, bridge)
        print(f'TWS_IDENTITY_OK; PID={target.pid}; OBSERVE_ONLY', flush=True)

        def confirm():
            print('AUTHENTICATED_PAPER_UI_STABLE; FENCE_PENDING=True', flush=True)
            print('Confirm the current TWS window is authenticated in Paper mode.')
            return input('Type RESOLVE TWS PENDING: ') == 'RESOLVE TWS PENDING'

        fence.recover(proof, confirm=confirm)
        print('FENCE_PENDING=False; PREVIOUS_PENDING_ARCHIVED=True')
    print('G07-05B-05G-04 PASS; NO_SUBMIT; BROKER_READY=UNVERIFIED')


_CODES = frozenset({
    'WINDOWS_PYTHON_REQUIRED', 'OPERATOR_CONFIRMATION_REQUIRED',
    'OPERATOR_PID_MISMATCH', 'TWS_PATH_INVALID', 'TWS_CONTEXT_DENIED',
    'INHERITED_TWS_PENDING_REQUIRED', 'AUTHENTICATED_PAPER_REQUIRED',
    'AUTHENTICATED_UI_CHANGED', 'PENDING_ARCHIVE_INVALID',
    'FENCE_TRANSITION_FAILED', 'FENCE_UNAVAILABLE', 'FENCE_STATE_INVALID',
    'IDENTITY_CHANGED', 'IDENTITY_INVALID', 'IDENTITY_QUERY_FAILED',
    'PROCESS_NOT_ALIVE', 'FOREIGN_USER', 'FOREIGN_SESSION',
    'TARGET_PATH_MISMATCH', 'TARGET_ABSENT_OR_AMBIGUOUS',
    'TARGET_IDENTITY_MISMATCH', 'TARGET_CHANGED', 'WINDOW_COUNT_INVALID',
    'JAB_DLL_HASH_MISMATCH', 'JAB_ROOT_TIMEOUT', 'JAB_QUIT',
    'CONTEXT_INFO_FAILED', 'ROOT_UNAVAILABLE', 'TREE_LIMIT',
    'CHILD_COUNT_INVALID', 'CHILD_UNAVAILABLE', 'LOCAL_STATE_PATH_REQUIRED',
})


def main(argv=None):
    parser = argparse.ArgumentParser(description='G07-05B-05G-04 TEST_ONLY')
    parser.add_argument('--config', type=Path)
    parser.add_argument('--confirm-authenticated-tws', action='store_true')
    parser.add_argument('--pid', type=int, required=True)
    args = parser.parse_args(argv)
    try:
        run(args)
        return 0
    # Не друкуємо довільний текст помилки/UI, лише фіксований код.
    # noinspection PyBroadException
    except (Exception, KeyboardInterrupt) as exc:
        code = (
            exc.args[0] if len(exc.args) == 1 and type(exc.args[0]) is str
            and exc.args[0] in _CODES else type(exc).__name__
        )
        print(f'G07-05B-05G-04 BLOCKED; CODE={code}; CHECK_STATE; NO_RETRY')
        print('DO_NOT_DELETE_FENCE')
        return 2
    finally:
        print('guardian_broker_requests=0; launch_actions=0; submit_actions=0')


if __name__ == '__main__':
    raise SystemExit(main())
