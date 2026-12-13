"""G07-05A-09: явне операторське відновлення лише LGE AuthFence.

Не виконує Submit, не отримує секрети, не запускає застосунки.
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
from guardian.LGE_Guardian import DEFAULT_GATEWAY, resolve_profiles
from guardian.lge_native_auth import LgeUIA, fence_directory
from guardian.lge_process_group import LgeGroupGuard
from guardian.windows_backend import WindowsBackend


def authenticated_snapshot(ui, guard):
    guard.verify()
    observed = ui.authenticated_window()
    guard.verify()
    if observed is None:
        raise RuntimeError('AUTHENTICATED_UI_REQUIRED')
    return observed


class LgeOperatorFence(AuthFence):
    """Окремий операторський шлях; загальний контракт AuthFence незмінний."""

    def require_inherited_pending(self):
        if self._armed_here or not self.pending():
            raise RuntimeError('INHERITED_PENDING_REQUIRED')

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

    def recover(self, ui, guard, *, confirm, pause=time.sleep):
        self.require_inherited_pending()
        initial = authenticated_snapshot(ui, guard)
        pause(0.5)
        if authenticated_snapshot(ui, guard) != initial:
            raise RuntimeError('AUTHENTICATED_UI_CHANGED')
        if confirm() is not True:
            raise RuntimeError('OPERATOR_CONFIRMATION_REQUIRED')
        if authenticated_snapshot(ui, guard) != initial:
            raise RuntimeError('AUTHENTICATED_UI_CHANGED')
        archive = self.archive_pending()
        print(f'PENDING_ARCHIVE={archive}', flush=True)
        # Після копіювання знову перевіряємо групу та те саме головне вікно.
        if authenticated_snapshot(ui, guard) != initial:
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
    if not args.confirm_authenticated_lge or not sys.stdin.isatty():
        raise RuntimeError('OPERATOR_CONFIRMATION_REQUIRED')
    profiles, _ = resolve_profiles(args.config, {})
    path = profiles['LGE']
    if not path or ntpath.basename(path).casefold() != 'lge.exe':
        raise RuntimeError('LGE_PATH_INVALID')
    paths = [p for p in profiles.values() if p]
    backend = WindowsBackend([*paths, DEFAULT_GATEWAY, r'C:\Jts\tws.exe'])
    with LgeOperatorFence(fence_directory()) as fence:
        fence.require_inherited_pending()
        guard = LgeGroupGuard(backend, path, isolated=True)
        parent, child = guard.parent.target.pid, guard.child.target.pid
        if (parent, child) != (args.parent_pid, args.gui_pid):
            raise RuntimeError('OPERATOR_PID_MISMATCH')
        ui = LgeUIA(guard)
        print(f'GROUP_OK; PARENT_PID={parent}; GUI_PID={child}', flush=True)

        def confirm():
            print('AUTHENTICATED_UI_STABLE; FENCE_PENDING=True', flush=True)
            print('Confirm the current LGE window is authenticated.')
            return input('Type RESOLVE LGE PENDING: ') == 'RESOLVE LGE PENDING'

        fence.recover(ui, guard, confirm=confirm)
        print('FENCE_PENDING=False; PREVIOUS_PENDING_ARCHIVED=True')
    print('G07-05A-09 PASS; NO_SUBMIT; BROKER_READY=UNVERIFIED')


def main(argv=None):
    parser = argparse.ArgumentParser(description='G07-05A-09 LGE fence recovery')
    parser.add_argument('--config', type=Path)
    parser.add_argument('--confirm-authenticated-lge', action='store_true')
    parser.add_argument('--parent-pid', type=int, required=True)
    parser.add_argument('--gui-pid', type=int, required=True)
    args = parser.parse_args(argv)
    try:
        run(args)
        return 0
    # Не виводимо довільні COM-помилки або дані UI.
    # noinspection PyBroadException
    except (Exception, KeyboardInterrupt) as exc:
        code = str(exc) if type(exc) is RuntimeError else type(exc).__name__
        if code not in {
            'WINDOWS_PYTHON_REQUIRED', 'OPERATOR_CONFIRMATION_REQUIRED',
            'LGE_PATH_INVALID', 'OPERATOR_PID_MISMATCH',
            'INHERITED_PENDING_REQUIRED', 'AUTHENTICATED_UI_REQUIRED',
            'AUTHENTICATED_UI_CHANGED', 'PENDING_ARCHIVE_INVALID',
            'FENCE_TRANSITION_FAILED', 'LGE_GROUP_INVALID',
            'LGE_WINDOW_AMBIGUOUS', 'LGE_WINDOW_CHANGED', 'IDENTITY_CHANGED',
            'ISOLATION_REQUIRED', 'UIA_ROOT_INVALID', 'UIA_ROOT_NOT_READY',
        }:
            code = type(exc).__name__
        print(f'G07-05A-09 BLOCKED; CODE={code}; CHECK_STATE; NO_RETRY')
        print('DO_NOT_DELETE_FENCE')
        return 2
    finally:
        print('guardian_broker_requests=0; launch_actions=0; submit_actions=0')


if __name__ == '__main__':
    raise SystemExit(main())
