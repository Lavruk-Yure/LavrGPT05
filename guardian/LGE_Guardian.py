"""G03-02 TEST_ONLY: автономна точка входу LGE_Guardian.exe.

Читає Windows inventory G02 та локальну TCP LISTEN таблицю. Не запускає
і не зупиняє застосунки, не відкриває broker connection, не змінює LGE.
Окремий Windows EXE збирається на LAVRUK; Python на сервері не потрібен.
"""

import argparse
import ntpath
import os
import sys
from pathlib import Path

from guardian.guardian_config import executable_key, load_profiles
from guardian.windows_backend import WindowsBackend


VERSION = '0.3.2-test'
DEFAULT_GATEWAY = r'C:\Jts\ibgateway\1050\ibgateway.exe'
DEFAULT_LGE = r'D:\LGE\LGE.exe'


def observe(backend, profiles, port):
    """Повертає фактичні стани профілів без запиту запуску процесів."""
    inventory = backend.snapshot()
    results = []
    for name, path in profiles.items():
        if path is None:
            results.append((name, 'NOT_CONFIGURED', None, None))
            continue
        key = executable_key(path)
        basename = ntpath.basename(path).casefold()
        candidates = [
            p for p in inventory
            if ntpath.basename(p.executable).casefold() == basename
        ]
        if not candidates:
            results.append((name, 'ABSENT', None, None))
            continue
        if len(candidates) != 1 or any(
            executable_key(p.executable) != key
            or p.session_id != backend.session_id for p in candidates
        ):
            results.append((name, 'CONFLICT', None, None))
            continue
        pid = candidates[0].pid
        listener = None
        if name == 'IB_GATEWAY':
            try:
                listener = backend.listener_status(port, pid)
            except (OSError, ValueError):
                listener = 'UNKNOWN'
        results.append((name, 'PRESENT', pid, listener))
    return results


def default_config_path():
    """Конфігурація поряд з EXE, а не в тимчасовій папці PyInstaller."""
    entry = sys.executable if getattr(sys, 'frozen', False) else __file__
    return Path(entry).resolve().parent / 'LGE_Guardian.conf'


def resolve_profiles(config_path, overrides):
    """Читає шляхи G01; явні CLI-параметри мають вищий пріоритет.

    Відсутня конфігурація допускається лише без явного --config.
    Політики запуску не використовуються у режимі OBSERVE_ONLY.
    """
    path = Path(config_path) if config_path is not None else default_config_path()
    profiles = {'IB_GATEWAY': DEFAULT_GATEWAY, 'TWS': None, 'LGE': DEFAULT_LGE}
    if config_path is not None or path.exists():
        loaded = load_profiles(path)
        if set(loaded) != set(profiles):
            raise ValueError('Expected IB_GATEWAY, TWS and LGE profiles')
        profiles = {name: loaded[name].executable for name in profiles}
        source = str(path)
    else:
        source = 'DIAGNOSTIC_DEFAULTS'
    for name, value in overrides.items():
        if value is not None:
            profiles[name] = value
    keys = set()
    for value in profiles.values():
        if value is None:
            continue
        drive, tail = ntpath.splitdrive(value)
        if not drive or not tail.startswith(('\\', '/')):
            raise ValueError('Expected an absolute Windows executable path')
        if ntpath.splitext(value)[1].casefold() != '.exe':
            raise ValueError('Expected an EXE file path')
        key = executable_key(value)
        if key in keys:
            raise ValueError('Duplicate executable path')
        keys.add(key)
    return profiles, source


def main(argv=None):
    """Консольна перевірка без запуску або зупинення процесів."""
    parser = argparse.ArgumentParser(description='LGE Guardian G03-02 OBSERVE_ONLY')
    parser.add_argument('--version', action='version', version=VERSION)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--gateway-path')
    parser.add_argument('--lge-path')
    parser.add_argument('--tws-path')
    parser.add_argument('--port', type=int, default=4002)
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error('Invalid TCP port')
    overrides = {
        'IB_GATEWAY': args.gateway_path,
        'TWS': args.tws_path,
        'LGE': args.lge_path,
    }
    print(f'LGE Guardian {VERSION}')
    print(f'mode=OBSERVE_ONLY computer={os.environ.get("COMPUTERNAME", "UNKNOWN")}')
    print(f'frozen={bool(getattr(sys, "frozen", False))}')
    try:
        profiles, source = resolve_profiles(args.config, overrides)
        print(f'config={source}')
        backend = WindowsBackend([p for p in profiles.values() if p])
        print(f'session_id={backend.session_id}')
        for name, path in profiles.items():
            print(f'{name} path={path or "NOT_CONFIGURED"}')
        results = observe(backend, profiles, args.port)
        for name, state, pid, listener in results:
            print(f'{name} state={state} pid={pid or "-"} listener={listener or "-"}')
    except (OSError, ValueError, TypeError, KeyError, RuntimeError) as exc:
        print(f'OBSERVATION_ERROR {type(exc).__name__}: {exc}')
        print('G03-02 FAIL')
        return 1
    print('broker_requests=0')
    print('broker_execution_attempted=False')
    print('real_application_launches=0')
    # PASS denotes successful observation, not healthy/authenticated brokers.
    print('G03-02 OBSERVE_PASS')
    return 0


if __name__ == '__main__':
    sys.exit(main())
