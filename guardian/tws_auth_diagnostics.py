"""G07-05B-05G-06 TEST_ONLY: фіксовані коди відмови TWS worker.

Лише exit code приватного JobWorker і allowlist; без stdout worker,
довільного тексту, UI-даних, паролів, файлів або зміни дозволів.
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

    def mark(self, stage: Stage):
        self.stage = stage

    def failure(self, exc):
        return _BASE + self.stage * _STRIDE + _REASON_IDS[error_reason(exc)]


def result_fields(result):
    """Не класифікує дозволи: будь-який ненульовий exit code — відмова."""
    if type(result) is not int or not 0 <= result <= 0xFFFFFFFF:
        return 'STAGE=UNKNOWN; CODE=INVALID_RESULT; RETURN_CODE=-'
    if result == 0:
        return 'STAGE=COMPLETE; CODE=SUCCESS; RETURN_CODE=0'
    stage, reason = divmod(result - _BASE, _STRIDE)
    if (Stage.SETUP <= stage <= Stage.POST_SUBMIT_WAIT
            and 1 <= reason <= len(_REASONS)):
        return (f'STAGE={Stage(stage).name}; CODE={_REASONS[reason - 1]}; '
                f'RETURN_CODE={result}')
    return f'STAGE=UNKNOWN; CODE=UNCLASSIFIED_EXIT; RETURN_CODE={result}'
