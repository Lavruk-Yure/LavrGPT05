"""G07-05B-05G-06 TEST_ONLY: фіксовані коди відмови TWS worker.

Лише exit code приватного JobWorker і allowlist; без stdout worker,
довільного тексту, секретів, файлів або зміни дозволів.
G07-05B-05G-42: лише прапорці дозволених маркерів і категорія кількості DATA.
"""

from enum import IntEnum


class Stage(IntEnum):
    SETUP = 1
    LOGIN_CONTEXT = 2
    IPC = 3
    FORM_PREPARE = 4
    FORM_INPUT = 5
    FORM_SUBMIT = 6
    CLICK_ATTEMPTED = 7
    SUBMIT_RETURNED = 8
    POST_SUBMIT_WINDOWS = 9
    POST_SUBMIT_SCAN = 10
    POST_SUBMIT_VERIFY = 11
    POST_SUBMIT_WAIT = 12


# Значення індексів утворюють протокол між worker та його батьком.
# Тільки цей словник дозволених констант, незалежно від тексту винятку.
_REASONS = (
    'OTHER_EXCEPTION', 'OTHER_RUNTIME_ERROR', 'OTHER_OS_ERROR', 'INTERRUPTED',
    'OWNER_CHANGED', 'IDENTITY_CHANGED', 'IDENTITY_QUERY_FAILED',
    'PROCESS_NOT_ALIVE', 'FOREIGN_SESSION', 'FOREIGN_USER',
    'TARGET_ABSENT_OR_AMBIGUOUS', 'TARGET_IDENTITY_MISMATCH',
    'TARGET_PATH_MISMATCH', 'TARGET_CHANGED', 'COEXISTENCE_INVENTORY_INVALID',
    'COEXISTENCE_INVENTORY_CHANGED', 'BROKER_CONTEXT_CONFLICT',
    'LGE_GROUP_INVALID', 'LGE_GROUP_CHANGED', 'LGE_STAMP_CHANGED',
    'FENCE_UNAVAILABLE', 'FENCE_SCHEMA_INVALID', 'FENCE_PENDING_REQUIRED',
    'WORKER_DISPATCH_BLOCKED', 'WINDOW_COUNT_INVALID',
    'WINDOW_CONTEXT_CHANGED', 'OPERATOR_REQUIRED_WINDOW_CHANGE',
    'JAB_DLL_HASH_MISMATCH', 'JAB_ROOT_TIMEOUT', 'JAB_QUIT',
    'ROOT_UNAVAILABLE', 'CONTEXT_INFO_FAILED', 'CHILD_UNAVAILABLE',
    'CHILD_COUNT_INVALID', 'TREE_LIMIT', 'DUPLICATE_FIELD',
    'FORM_OR_MODE_BLOCKED', 'LOGIN_ACTION_INVALID', 'LOGIN_BUTTON_CHANGED',
    'LOGIN_BUTTON_ALREADY_ENABLED', 'LOGIN_BUTTON_STATE_TIMEOUT',
    'FIELD_CHANGED', 'FIELD_WRITE_FAILED', 'INPUT_CONFIRMATION_BLOCKED',
    'SUBMIT_BLOCKED', 'PROTECTED_SUBMIT_BLOCKED', 'MANUAL_CLEAR_REQUIRED',
    'AUTHENTICATED_UI_TIMEOUT', 'IPC_HEADER_INVALID', 'IPC_PAYLOAD_INVALID',
    'INPUT_NOT_SUPPORTED', 'ACTION_COUNT_INVALID', 'JOB_QUERY_FAILED',
    'JOB_MEMBERSHIP_REQUIRED', 'IDENTITY_INVALID', 'DUPLICATE_CONTROL',
    'COEXISTENCE_PATH_MISMATCH', 'LGE_STAMP_INVALID', 'TRANSFER_BLOCKED',
    'EMPTY_INPUT', 'AUTH_WORKER_TIMEOUT', 'AUTH_TIMEOUT',
    'IPC_WRITE_FAILED_OR_TIMEOUT', 'IPC_WRITER_EXIT_UNCONFIRMED',
    'WORKER_EXIT_CODE_FAILED', 'WORKER_EXIT_UNCONFIRMED', 'WORKER_WAIT_FAILED',
    'CREATE_JOB_FAILED', 'SET_JOB_FAILED', 'CREATE_PROCESS_FAILED',
    'ATTR_SIZE_INVALID', 'ATTR_INIT_FAILED', 'ATTR_JOB_FAILED',
    'ATTR_HANDLES_FAILED', 'RESUME_FAILED', 'WORKER_UNAVAILABLE',
)
_BASE = 1000
_STRIDE = 100
_REASON_IDS = {reason: index for index, reason in enumerate(_REASONS, 1)}

# Окремий діапазон, не змінюємо індекси попередніх кодів.
_MARKER_FIELDS = (
    ('simulated trading', 'SIMULATED_TRADING'),
    ('mosaic', 'MOSAIC'),
    ('new window', 'NEW_WINDOW'),
    ('paper log in', 'PAPER_LOG_IN'),
)
_DATA_COUNTS = ('0', '1', '2_PLUS')
_SCAN_RETRIES = ('NONE', 'JAB_ROOT_TIMEOUT', 'CHILD_UNAVAILABLE')
_NO_SCAN = 2**len(_MARKER_FIELDS) * len(_DATA_COUNTS)
_SNAPSHOT_COUNT = _NO_SCAN + 1
_DETAIL_BASE = 3000
_DETAIL_LIMIT = _DETAIL_BASE + _SNAPSHOT_COUNT * len(_SCAN_RETRIES)


def error_reason(exc):
    """Відомий код або загальна категорія; не повертаємо текст винятку."""
    if isinstance(exc, KeyboardInterrupt):
        return 'INTERRUPTED'
    if isinstance(exc, (RuntimeError, OSError, ValueError)):
        # Windows require() передає OSError(winerror, fixed_reason).
        args = exc.args
        code = args[0] if len(args) == 1 else None
        if isinstance(exc, OSError) and len(args) == 2 and type(args[0]) is int:
            code = args[1]
        if type(code) is str and code in _REASON_IDS:
            return code
    if isinstance(exc, OSError):
        return 'OTHER_OS_ERROR'
    if isinstance(exc, RuntimeError):
        return 'OTHER_RUNTIME_ERROR'
    return 'OTHER_EXCEPTION'


class WorkerDiagnostic:
    def __init__(self):
        self.stage = Stage.SETUP
        self._snapshot = _NO_SCAN
        self._retry = 0

    def mark(self, stage: Stage):
        self.stage = stage

    def post_submit_snapshot(self, markers, data_count):
        """Тільки завершений scan: allowlist ознак і 0 / 1 / 2+ refs."""
        mask = sum(1 << index for index, (marker, _) in enumerate(_MARKER_FIELDS)
                   if marker in markers)
        self._snapshot = mask * len(_DATA_COUNTS) + min(data_count, 2)

    def post_submit_retry(self, code):
        self._retry = _SCAN_RETRIES.index(code)

    def failure(self, exc):
        reason = error_reason(exc)
        if (self.stage == Stage.POST_SUBMIT_WAIT
                and reason == 'AUTHENTICATED_UI_TIMEOUT'):
            return _DETAIL_BASE + self._retry * _SNAPSHOT_COUNT + self._snapshot
        return _BASE + self.stage * _STRIDE + _REASON_IDS[reason]


def _timeout_fields(result):
    retry, snapshot = divmod(result - _DETAIL_BASE, _SNAPSHOT_COUNT)
    fields = [
        'STAGE=POST_SUBMIT_WAIT', 'CODE=AUTHENTICATED_UI_TIMEOUT',
        f'RETURN_CODE={result}', f'SCAN_RETRY={_SCAN_RETRIES[retry]}',
    ]
    if snapshot == _NO_SCAN:
        fields.append('LAST_COMPLETE_SCAN=NONE')
    else:
        mask, count = divmod(snapshot, len(_DATA_COUNTS))
        fields.append('LAST_COMPLETE_SCAN=PRESENT')
        for index, (_, name) in enumerate(_MARKER_FIELDS):
            fields.append(f'{name}={"YES" if mask & (1 << index) else "NO"}')
        fields.append(f'DATA_REFS={_DATA_COUNTS[count]}')
    return '; '.join(fields)


def result_fields(result):
    """Не класифікує дозволи: будь-який ненульовий exit code — відмова."""
    if type(result) is not int or not 0 <= result <= 0xFFFFFFFF:
        return 'STAGE=UNKNOWN; CODE=INVALID_RESULT; RETURN_CODE=-'
    if result == 0:
        return 'STAGE=COMPLETE; CODE=SUCCESS; RETURN_CODE=0'
    if _DETAIL_BASE <= result < _DETAIL_LIMIT:
        return _timeout_fields(result)
    stage, reason = divmod(result - _BASE, _STRIDE)
    if (Stage.SETUP <= stage <= Stage.POST_SUBMIT_WAIT
            and 1 <= reason <= len(_REASONS)):
        return (f'STAGE={Stage(stage).name}; CODE={_REASONS[reason - 1]}; '
                f'RETURN_CODE={result}')
    return f'STAGE=UNKNOWN; CODE=UNCLASSIFIED_EXIT; RETURN_CODE={result}'
