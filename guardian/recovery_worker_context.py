"""G07-05B-03D2 TEST_ONLY: контекст для дочірніх workers.

Службові argv, без credentials або SID. Відсутність прапорця залишає
старий режим. Worker заново читає identity та повний inventory.
"""

import argparse

from guardian.guardian_config import executable_key

FLAG = '--test-coexistence'


def add_worker_context(parser):
    parser.add_argument(FLAG, nargs=6, help=argparse.SUPPRESS)


def _stamp(values):
    if len(values) != 4 or any(
        not isinstance(v, str) or not v.isascii() or not v.isdecimal()
        or len(v) > 20 for v in values
    ):
        raise RuntimeError('LGE_STAMP_INVALID')
    stamp = tuple(map(int, values))
    if stamp == (0, 0, 0, 0):
        return stamp
    parent, parent_created, child, child_created = stamp
    if not (0 < parent < 2**32 and 0 < child < 2**32 and parent != child
            and 0 < parent_created < child_created < 2**64):
        raise RuntimeError('LGE_STAMP_INVALID')
    return stamp


def command_context(context, guard, paths):
    """Фіксуємо контекст перед dispatch; не приймаємо нову групу LGE."""
    if not context.matches_paths(paths):
        raise RuntimeError('COEXISTENCE_PATH_MISMATCH')
    stamp = context.worker_stamp(guard)
    other = 'TWS' if guard.profile == 'IB_GATEWAY' else 'IB_GATEWAY'
    return [FLAG, paths[other], paths['LGE'], *map(str, stamp)]


def worker_context(args, guard, backend, api):
    """None — старий режим; інакше незалежна повна перевірка worker."""
    values = getattr(args, 'test_coexistence', None)
    if values is None:
        return None
    if len(values) != 6:
        raise RuntimeError('LGE_STAMP_INVALID')
    other_path, lge_path, *raw_stamp = values
    expected = _stamp(raw_stamp)
    profile = guard.profile
    other = 'TWS' if profile == 'IB_GATEWAY' else 'IB_GATEWAY'
    other_arg = 'tws' if other == 'TWS' else 'gateway'
    for name, path in ((other_arg, other_path), ('lge', lge_path)):
        supplied = getattr(args, name, None)
        if supplied is not None and executable_key(supplied) != executable_key(path):
            raise RuntimeError('COEXISTENCE_PATH_MISMATCH')
    paths = {profile: guard.target.executable, other: other_path, 'LGE': lge_path}
    # Lazy import: coexistence має залежність від native session.
    from guardian.recovery_coexistence import BrokerCoexistence

    context = BrokerCoexistence(
        profile, paths, api=backend.api, identity_api=api,
        session_provider=backend.session_provider, owner_pid=guard.owner_pid,
    )

    def verify():
        if context.worker_stamp(guard) != expected:
            raise RuntimeError('LGE_STAMP_CHANGED')
        return guard.verify()

    verify()
    return verify
