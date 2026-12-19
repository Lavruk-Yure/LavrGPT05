"""G07-05B-05G-09 TEST_ONLY: діагностика існуючого Paper TWS.

Використовує штатний TEST_ONLY observation worker без зміни його логіки.
Лише DATA/Close у Connections; без launch, Submit, credentials та Broker API.
"""

import argparse
import ntpath
import os
import re
import subprocess
import sys
from pathlib import Path

from guardian import native_recovery as native
from guardian import tws_native_recovery as tws
from guardian import tws_ready_probe as ready
from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import Observation
from guardian.java_access_bridge import _decode
from guardian.LGE_Guardian import resolve_profiles
from guardian.process_identity import IdentityGuard, WindowsIdentityAPI
from guardian.recovery_worker_context import FLAG, add_worker_context
from guardian.tws_active_recovery import fence_path
from guardian.windows_backend import WindowsBackend

TEST_ID = 'G07-05B-05G-09'
METADATA_TEST_ID = 'G07-05B-05G-18'
METADATA_FLAG = '--main-metadata-only'
PROBE_CODES = frozenset({
    'ACTION_INVALID', 'AUTHENTICATED_UI_CHANGED', 'AUTHENTICATED_UI_REQUIRED',
    'BUTTON_AMBIGUOUS', 'BUTTON_CHANGED', 'CLICK_OUTCOME_UNKNOWN',
    'DIALOG_CHANGED', 'INITIAL_WINDOW_COUNT_INVALID', 'PRIMARY_AMBIGUOUS',
    'PRIMARY_STATUS_AMBIGUOUS', 'PRIMARY_STATUS_UNKNOWN', 'REPEAT_BLOCKED',
    'UNEXPECTED_WINDOW_CHANGE', 'WINDOW_TIMEOUT',
})
SCOPE_CODES = frozenset({
    'WINDOWS_PYTHON_REQUIRED', 'CONFIRM_PAPER_OBSERVE_REQUIRED',
    'PROFILE_PATH_MISMATCH', 'FENCE_UNAVAILABLE', 'FENCE_PENDING',
    'WORKER_SCOPE_INVALID', 'SESSION_CHANGED', 'WORKER_OBSERVATION_INVALID',
    'WORKER_PROTOCOL_INVALID', 'FENCE_CHANGED',
})
ACTIONS = (b'DATA_CLICK_ATTEMPTED', b'CLOSE_CLICK_ATTEMPTED')


def code_of(exc, allowed):
    if len(exc.args) == 1 and type(exc.args[0]) is str:
        if exc.args[0] in allowed:
            return exc.args[0]
    return 'OTHER'


def report_error(exc):
    print(f'JAB_WORKER_DIAG; {native.diagnostic_fields(exc)}', flush=True)
    print(f'TWS_READY_CODE; {code_of(exc, PROBE_CODES | SCOPE_CODES)}',
          flush=True)


def metadata_hint(buf):
    """Фіксовані ознаки метаданих DATA; це НЕ доказ PRIMARY_CONNECTED."""
    text = ' '.join(_decode(buf).casefold().split())
    if not text:
        return 'EMPTY'
    if text == 'data':
        return 'DATA'
    if text == 'market data connectivity status':
        return 'CONNECTIVITY_LABEL'
    # Відомі слова, без запису довільного тексту, навіть якщо є акаунт.
    negative = re.search(r'\b(?:disconnected|not connected|offline)\b', text)
    positive = re.search(r'\bconnected\b', text)
    if negative and positive:
        return 'AMBIGUOUS_HINT'
    if negative:
        return 'DISCONNECTED_HINT'
    if positive:
        return 'CONNECTED_HINT'
    return 'OTHER'


def inspect_main(api, verify):
    """Тільки доступні метадані головного Paper-вікна; без click."""
    windows = verify()
    if len(windows) != 1:
        raise RuntimeError('INITIAL_WINDOW_COUNT_INVALID')
    hwnd = next(iter(windows))
    with ready.scan(api, hwnd, 'data') as (vm, refs, markers, labels):
        if not ready.authenticated(markers):
            raise RuntimeError('AUTHENTICATED_UI_REQUIRED')
        if len(refs) != 1:
            raise RuntimeError('BUTTON_AMBIGUOUS')
        verify(windows)
        info = api.info(vm, refs[0])
        if not ready.button_matches(info, 'data'):
            raise RuntimeError('BUTTON_CHANGED')
        name = metadata_hint(info.name)
        description = metadata_hint(info.description)
        try:
            primary = ready.primary_status(labels).upper()
        except RuntimeError as exc:
            if exc.args not in (('PRIMARY_AMBIGUOUS',),
                                ('PRIMARY_STATUS_AMBIGUOUS',)):
                raise
            primary = 'UNVERIFIED'
        verify(windows)
    verify(windows)
    return (f'TWS_MAIN_METADATA; PAPER_UI=AUTHENTICATED; DATA_NAME={name}; '
            f'DATA_DESCRIPTION={description}; PRIMARY_ROW={primary}')


def worker(args):
    if (not args.confirm_paper_observe or args.test_coexistence is None
            or args.test_coexistence[2:] != ['0', '0', '0', '0']
            or not args.tws or not args.owner_pid or not args.owner_created
            or not args.created or args.pid <= 0):
        raise RuntimeError('WORKER_SCOPE_INVALID')
    if getattr(args, 'main_metadata_only', False):
        print(tws.worker(args, observer=inspect_main), flush=True)
        return
    result = tws.worker(args)
    if not isinstance(result, Observation):
        raise RuntimeError('WORKER_OBSERVATION_INVALID')
    print(result.value, flush=True)


def report_actions(stderr):
    lines = (stderr or b'').splitlines()
    data, close = (lines.count(action) for action in ACTIONS)
    # Лише відомі маркери; stderr не передаємо користувачу.
    print(f'DATA_CLICK_ATTEMPTS={data}; CLOSE_CLICK_ATTEMPTS={close}',
          flush=True)
    return data, close


def report_failure(stdout):
    output = stdout or b''
    # noinspection PyProtectedMember
    fields = native._validated_worker_diag(output)
    print(f'TWS_READY_DIAG; {fields or "STATUS=NO_STRUCTURED_DIAG"}',
          flush=True)
    records = output.splitlines()
    codes = [
        code for code in sorted(PROBE_CODES | SCOPE_CODES | {'OTHER'})
        if f'TWS_READY_CODE; {code}'.encode('ascii') in records
    ]
    code = codes[0] if len(codes) == 1 else 'OTHER'
    print(f'TWS_READY_CODE={code}', flush=True)


def run_probe(command):
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=native.WORKER_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        report_actions(exc.stderr)
        print('TWS_READY_RESULT; CODE=JAB_WORKER_TIMEOUT; NO_RETRY', flush=True)
        return False
    attempts = report_actions(result.stderr)
    if result.returncode != 0:
        report_failure(result.stdout)
        print(f'TWS_READY_RESULT; CODE=JAB_WORKER_FAILED; '
              f'RETURN_CODE={result.returncode}; NO_RETRY', flush=True)
        return False
    for observation in Observation:
        if result.stdout.strip() == observation.value.encode('ascii'):
            print(f'TWS_READY_RESULT; OBSERVATION={observation.value}', flush=True)
            return observation == Observation.CONNECTED and attempts == (1, 1)
    raise RuntimeError('WORKER_PROTOCOL_INVALID')


def validated_metadata(stdout):
    # Жодного довільного тексту від worker; лише точний фіксований протокол.
    hint = (rb'(?:EMPTY|DATA|CONNECTIVITY_LABEL|AMBIGUOUS_HINT|'
            rb'DISCONNECTED_HINT|CONNECTED_HINT|OTHER)')
    pattern = (rb'TWS_MAIN_METADATA; PAPER_UI=AUTHENTICATED; DATA_NAME=' + hint
               + rb'; DATA_DESCRIPTION=' + hint
               + rb'; PRIMARY_ROW=(?:CONNECTED|DISCONNECTED|UNVERIFIED)')
    line = stdout.strip()
    if re.fullmatch(pattern, line) is None:
        return None
    return line.decode('ascii')


def run_metadata_probe(command):
    try:
        result = subprocess.run(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, timeout=native.WORKER_TIMEOUT, check=False,
        )
    except subprocess.TimeoutExpired as exc:
        report_actions(exc.stderr)
        print('TWS_MAIN_METADATA_BLOCKED; CODE=JAB_WORKER_TIMEOUT', flush=True)
        return False
    attempts = report_actions(result.stderr)
    if result.returncode != 0:
        report_failure(result.stdout)
        return False
    record = validated_metadata(result.stdout)
    if record is None or attempts != (0, 0):
        raise RuntimeError('WORKER_PROTOCOL_INVALID')
    print(record, flush=True)
    print('BROKER_READY=UNVERIFIED; DIAGNOSTIC_ONLY', flush=True)
    return True


def run(args):
    if os.name != 'nt' or getattr(sys, 'frozen', False):
        raise RuntimeError('WINDOWS_PYTHON_REQUIRED')
    if not args.confirm_paper_observe:
        raise RuntimeError('CONFIRM_PAPER_OBSERVE_REQUIRED')
    if not 0 < args.pid <= 0xFFFFFFFF:
        raise RuntimeError('INVALID_PID')
    paths, _ = resolve_profiles(args.config, {})
    resolved = {}
    for name, exe in (('TWS', 'tws.exe'), ('IB_GATEWAY', 'ibgateway.exe'),
                      ('LGE', 'lge.exe')):
        candidate = paths[name]
        if not candidate or ntpath.basename(candidate).casefold() != exe:
            raise RuntimeError('PROFILE_PATH_MISMATCH')
        resolved[name] = candidate
    path = resolved['TWS']
    fence = AuthFence(fence_path().parent)
    if not fence.path.is_file():
        raise RuntimeError('FENCE_UNAVAILABLE')
    with fence:
        if fence.pending():
            raise RuntimeError('FENCE_PENDING')
        backend = WindowsBackend(resolved.values())
        guard = IdentityGuard(WindowsIdentityAPI(), 'TWS', path, args.pid)

        def verify():
            if backend.session_provider() != backend.session_id:
                raise RuntimeError('SESSION_CHANGED')
            native.verify_target(backend, guard, path)

        verify()
        target = guard.target
        command = [
            getattr(sys, '_base_executable', None) or sys.executable,
            '-m', 'guardian.tws_ready_diagnostic', '--worker',
            '--confirm-paper-observe', '--tws', path, '--pid', str(target.pid),
            '--created', str(target.created), '--owner-pid', str(guard.owner_pid),
            '--owner-created', str(guard.owner.created), FLAG,
            resolved['IB_GATEWAY'], resolved['LGE'], '0', '0', '0', '0',
        ]
        print(f'TWS_IDENTITY_OK; PID={target.pid}; FENCE_PENDING=False; '
              'OBSERVE_ONLY; NO_SUBMIT', flush=True)
        try:
            if getattr(args, 'main_metadata_only', False):
                command.append(METADATA_FLAG)
                passed = run_metadata_probe(command)
            else:
                passed = run_probe(command)
        finally:
            if fence.pending():
                raise RuntimeError('FENCE_CHANGED')
            print('FENCE_PENDING=False; FENCE_UNCHANGED=True', flush=True)
        verify()
        return passed


def main(argv=None):
    parser = argparse.ArgumentParser(description=f'{TEST_ID} TEST_ONLY')
    parser.add_argument('--pid', type=int, required=True)
    parser.add_argument('--config', type=Path)
    parser.add_argument('--confirm-paper-observe', action='store_true')
    parser.add_argument(METADATA_FLAG, action='store_true')
    parser.add_argument('--worker', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--tws', help=argparse.SUPPRESS)
    for name in ('created', 'owner-pid', 'owner-created'):
        parser.add_argument(f'--{name}', type=int, help=argparse.SUPPRESS)
    add_worker_context(parser)
    args = parser.parse_args(argv)
    test_id = METADATA_TEST_ID if args.main_metadata_only else TEST_ID
    if args.worker:
        try:
            worker(args)
            return 0
        # noinspection PyBroadException
        except (Exception, KeyboardInterrupt) as exc:
            report_error(exc)
            return 2
    try:
        passed = run(args)
        print(f'{test_id} {"PASS" if passed else "BLOCKED"}; NO_RETRY')
        return 0 if passed else 2
    # noinspection PyBroadException
    except (Exception, KeyboardInterrupt) as exc:
        report_error(exc)
        print(f'{test_id} BLOCKED; NO_RETRY')
        return 2
    finally:
        print('guardian_broker_requests=0; launch_actions=0; submit_actions=0')


if __name__ == '__main__':
    raise SystemExit(main())
