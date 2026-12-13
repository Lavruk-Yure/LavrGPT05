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

from guardian.guardian_config import (
    executable_key, load_profiles, validate_executable_paths,
)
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
        if name == 'LGE' and len(candidates) == 2:
            # Тільки підтверджена пара LGE; Gateway/TWS не змінюються.
            from guardian.lge_process_group import LgeGroupGuard
            try:
                group = LgeGroupGuard(backend, path)
                pid = group.verify().pid
                results.append((name, 'PRESENT', pid, None))
            except (OSError, ValueError, RuntimeError, AttributeError, KeyError):
                results.append((name, 'CONFLICT', None, None))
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
    validate_executable_paths(profiles)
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
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument('--gui', action='store_true')
    modes.add_argument('--provision-tws-fence', action='store_true')
    modes.add_argument('--confirm-isolated-paper-recovery', action='store_true')
    args = parser.parse_args(argv)
    if not 1 <= args.port <= 65535:
        parser.error('Invalid TCP port')
    overrides = {
        'IB_GATEWAY': args.gateway_path,
        'TWS': args.tws_path,
        'LGE': args.lge_path,
    }
    if args.gui:
        try:
            profiles, source = resolve_profiles(args.config, overrides)
            from guardian.guardian_gui import run_gui
            config_path = args.config or default_config_path()
            return run_gui(
                profiles, source, args.port, WindowsBackend, observe, config_path,
            )
        except (ImportError, OSError, ValueError, TypeError, KeyError,
                RuntimeError) as exc:
            print(f'GUI_BLOCKED; ERROR_TYPE={type(exc).__name__}')
            return 1
    if args.provision_tws_fence or args.confirm_isolated_paper_recovery:
        # Lazy import: OBSERVE_ONLY та попередні worker залишаються незалежними.
        from guardian import tws_recovery_session
        try:
            if os.name != 'nt' or getattr(sys, 'frozen', False):
                raise RuntimeError('WINDOWS_PYTHON_REQUIRED')
            if args.provision_tws_fence:
                return tws_recovery_session.provision()
            profiles, _ = resolve_profiles(args.config, overrides)
            print('G06-31E4 TWS_PAPER_RECOVERY; EXPLICIT_OPERATOR_MODE')
            result = tws_recovery_session.run(profiles)
            if result == 0:
                print('G06-31E4 PASS; INTENT=STOP; broker_requests=0')
            return result
        # Не виводимо текст непередбаченого винятку або credentials.
        # noinspection PyBroadException
        except (Exception, KeyboardInterrupt) as exc:
            print(f'TWS_RECOVERY_BLOCKED; CODE={tws_recovery_session.diagnostic(exc)}')
            print('CHECK_UI; NO_RETRY; DO_NOT_DELETE_FENCE')
            return 2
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
