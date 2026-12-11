"""G06-31C1: захищений одноразовий Submit для TWS Paper.

Не виконує JAB самостійно. Викликач забезпечує перевірку ідентичності,
знімки метаданих, контроль реального ref та ізольований контекст.
PENDING знімається окремо лише після підтвердження READY.
Один потік, один екземпляр транзакції; без гарантії атомарності UI.
"""

from guardian.tws_form import FORM_CANDIDATE, check_form


class ProtectedSubmit:
    """Одноразова транзакція TWS Paper; JAB-дію передає викликач."""

    def __init__(self, fence):
        self.fence = fence
        self.started = False
        self.input_complete = False
        self.consumed = False

    def begin(self, permitted):
        if (
            self.started
            or self.consumed
            or permitted is not True
            or self.fence.pending()
        ):
            return False
        self.started = True
        self.fence.arm()
        if not self.fence.pending():
            raise RuntimeError("FENCE_PENDING_REQUIRED")
        return True

    def begin_prearmed(self, permitted):
        """Лише worker після одноразового dispatch власником AuthFence.

        Не встановлює і не знімає PENDING. Дозвіл на dispatch перевіряє
        батьківський адаптер; worker перевіряє ідентичність і readonly fence.
        """
        if (
            self.started
            or self.consumed
            or permitted is not True
            or not self.fence.pending()
        ):
            return False
        self.fence.claim_submission()
        self.started = True
        return True

    def confirm_input(self, success):
        if not self.started or self.consumed or not self.fence.pending():
            return False
        if success is not True:
            self.consumed = True
            return False
        self.input_complete = True
        return True

    def submit(self, verify, observe, click):
        if self.consumed or not self.started or not self.input_complete:
            return False
        self.consumed = True
        if not self.fence.pending():
            return False

        def inspect():
            verify()
            controls, fields, ref, actions = observe()
            if check_form(controls, fields) != FORM_CANDIDATE:
                return None
            buttons = [
                c
                for c in controls
                if c.name == "Paper Log In" and c.role == "push button"
            ]
            if (
                len(buttons) != 1
                or "enabled" not in buttons[0].states
                or ref is None
                or actions != ("click",)
            ):
                return None
            verify()
            return controls, fields, ref, actions

        first = inspect()
        if first is None or inspect() != first:
            return False
        verify()
        if not self.fence.pending():
            return False
        # Викликач повторно перевіряє нативний ref перед дією.
        return click(first[2]) is True
