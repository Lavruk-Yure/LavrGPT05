"""Сумісність з діагностичними сценаріями G06-21/22/23.

Єдина реалізація розпізнавача — guardian.tws_form.
"""

from guardian.tws_form import (
    BLOCKED, FORM_CANDIDATE, LIVE, LOGIN_NAMES, LOGIN_STATES, MODE_NAMES,
    MODE_STATES, PAPER, VISIBLE, Control, check_form, classify,
)

__all__ = [
    'BLOCKED', 'FORM_CANDIDATE', 'LIVE', 'LOGIN_NAMES', 'LOGIN_STATES',
    'MODE_NAMES', 'MODE_STATES', 'PAPER', 'VISIBLE', 'Control', 'check_form',
    'classify',
]
