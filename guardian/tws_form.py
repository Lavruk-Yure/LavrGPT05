"""G06-24: розпізнавання форми TWS за метаданими (EN_ONLY).

Не є дозволом на авторизацію. Не виконує дій з інтерфейсом чи брокером.
"""

from dataclasses import dataclass

PAPER = 'PAPER'
LIVE = 'LIVE'
BLOCKED = 'OPERATOR_REQUIRED'
MODE_NAMES = {'Paper Trading': PAPER, 'Live Trading': LIVE}
LOGIN_NAMES = {'Paper Log In': PAPER, 'Log In': LIVE}
VISIBLE = frozenset({'showing', 'visible'})
MODE_STATES = VISIBLE | {'enabled', 'focusable'}
LOGIN_STATES = VISIBLE | {'focusable'}


@dataclass(frozen=True)
class Control:
    name: str
    role: str
    states: frozenset[str]
    action: bool = True


def classify(controls: tuple[Control, ...]) -> str:
    """Тільки метадані. Результат не є дозволом на авторизацію."""
    modes: dict[str, Control] = {}
    logins: list[str] = []
    for control in controls:
        if not VISIBLE.intersection(control.states):
            continue
        if control.role == 'toggle button' or control.name in MODE_NAMES:
            mode = MODE_NAMES.get(control.name)
            if (mode is None or mode in modes
                    or control.role != 'toggle button'
                    or not MODE_STATES <= control.states or not control.action):
                return BLOCKED
            modes[mode] = control
        elif control.name in LOGIN_NAMES:
            if (control.role != 'push button'
                    or not LOGIN_STATES <= control.states or not control.action):
                return BLOCKED
            logins.append(LOGIN_NAMES[control.name])
    if set(modes) != {PAPER, LIVE} or len(logins) != 1:
        return BLOCKED
    checked = [mode for mode, control in modes.items()
               if 'checked' in control.states]
    if len(checked) != 1 or checked[0] != logins[0]:
        return BLOCKED
    return checked[0]

FORM_CANDIDATE = 'FORM_CANDIDATE'


def check_form(
    controls: tuple[Control, ...], fields: tuple[tuple[str, bool], ...]
) -> str:
    """Критерій G06-20A/B/C: лише кандидат форми Paper, без дій."""
    if classify(controls) != PAPER:
        return BLOCKED
    if len(fields) != 2:
        return BLOCKED
    if fields.count(('text', True)) != 1:
        return BLOCKED
    if fields.count(('password text', True)) != 1:
        return BLOCKED
    return FORM_CANDIDATE
