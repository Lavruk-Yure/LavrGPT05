"""G07-05B-03B TEST_ONLY: допуск у точках нативного dispatch.

Ін'єкції launcher/exchange обов'язкові; штатні адаптери та GUI не змінено.
Токен незмінний протягом RUN. AuthFence належить потоку RecoveryPump.
"""

from guardian.auth_fence import AuthFence
from guardian.recovery_permission import RecoveryPermission
from guardian.worker_ipc import wipe


class NativeDispatchGate:
    """Бар'єр перед Popen та запуском активного worker, не замість IdentityGuard."""

    def __init__(self, permission: RecoveryPermission, lease: object,
                 fence: AuthFence, *, launcher, exchange):
        self._permission = permission
        self._lease = lease
        self._fence = fence
        self._launcher = launcher
        self._exchange = exchange

    def launch(self, args, *, cwd, shell, verify=None):
        """Підставляється як launcher WindowsBackend після його preflight."""
        def action():
            if self._fence.pending():
                raise RuntimeError('LAUNCH_FENCE_PENDING')
            if shell is not False:
                raise RuntimeError('LAUNCH_SHELL_DENIED')
            if verify is not None:
                verify()
            return self._launcher(args, cwd=cwd, shell=False)

        return self._permission.dispatch(self._lease, action)

    def exchange(self, frame: bytearray, command_factory, deadline: float) -> int:
        """Один worker на PENDING; делегат володіє frame після передачі.

        Контракт exchange_active: очищення frame при завершенні запису.
        Якщо dispatch відхилено до передачі, очищаємо буфер тут.
        """
        handed_off = False

        def action():
            nonlocal handed_off
            self._fence.claim_submission()
            handed_off = True
            worker_result = self._exchange(frame, command_factory, deadline)
            if type(worker_result) is not int or worker_result != 0:
                raise RuntimeError('NATIVE_SUBMISSION_UNCONFIRMED')
            if not self._fence.pending():
                raise RuntimeError('SUBMISSION_FENCE_CHANGED')
            return worker_result

        try:
            result = self._permission.dispatch(self._lease, action)
            if type(result) is not int:
                raise RuntimeError('NATIVE_SUBMISSION_UNCONFIRMED')
            return result
        finally:
            if not handed_off:
                wipe(frame)
