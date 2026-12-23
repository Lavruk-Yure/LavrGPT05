"""guardian.lge_recovery_run_test_only, G07-05B-05H-06-05-04.

Run under the login owner's instance lock and AuthFence. Feed every passive
observation to a single monotonic timer. Each dispatch gets a fresh H04
controller and one H05 login. Preserve the original Paper identity, shared
STOP event and RAM store. Report transitions without logging credentials.
A failed launch or login ends RUN. A latched block leaves passive monitoring
until STOP. Never start a broker, place orders or terminate a process.
"""

from pathlib import Path

from guardian import lge_launch_test_only as launch
from guardian.lge_monitor_test_only import State
from guardian.lge_passive_session_test_only import PassiveSession, SessionState
from guardian.lge_recovery_timer_test_only import (
    DELAYS, WINDOW_SECONDS, RecoveryTimer, TimerState,
)


def prepare_recovery(previous, watcher, store, fence, *, timer=None):
    """Revalidate loss for both the single and the repeated recovery modes."""
    path = previous.monitor.path
    permit = previous.permit
    # Keep the old watcher and process, but avoid retaining previous controllers
    # through their launch closures across successive recoveries.
    process = previous.process
    cancel = previous.cancel

    def allowed():
        return (
            not cancel.is_set() and process.poll() is not None
            and store.has_password() and fence.pending() is False
            and Path(path).is_file() and Path(path).with_name('LGE.conf').is_file()
        )

    pending_watcher = watcher

    def dispatch():
        nonlocal pending_watcher
        loss_watcher, pending_watcher = pending_watcher, None
        if loss_watcher is None:
            return False
        # Revalidate the original loss after the new controller's preparation.
        # A fresh controller alone cannot prove continuous absence.
        if (not allowed()
                or loss_watcher.tick().state != SessionState.RECOVERY_REQUIRED
                or not broker_ready(permit) or not allowed()):
            return False
        if timer is not None:
            # H04 has already confirmed absence in the fresh inventory.
            result = timer.tick(SessionState.RECOVERY_REQUIRED, claim=True)
            if result.state != TimerState.CLAIMED:
                return False
            print(
                f'TEST_ONLY RECOVERY_ATTEMPT {result.attempts_in_window}/'
                f'{len(DELAYS)} RAM_ONLY', flush=True,
            )
        return not cancel.is_set()

    if (not watcher.confirmed_loss or watcher.process is not process
            or not allowed() or permit.guard is None or permit() is not True
            or watcher.tick().state != SessionState.RECOVERY_REQUIRED):
        print('TEST_ONLY RECOVERY_BLOCKED PREFLIGHT NO_RETRY', flush=True)
        return None
    return launch.make_controller(
        path, permit.path, permit.port, previous=previous, dispatch_guard=dispatch,
    )


def broker_ready(permit):
    """Reject a changed broker, unverified listener or failed identity check."""
    try:
        return permit.guard is not None and permit() is True
    except (OSError, RuntimeError, ValueError):
        return False


def inventory_block(status, watcher):
    """Latch conflicts proving foreign ownership or contradicting verified loss."""
    obs = status.observation
    if obs is None or obs.state != State.CONFLICT:
        return False
    return watcher.confirmed_loss or obs.reason in {
        'LGE_CONFLICT', 'FOREIGN_USER', 'FOREIGN_SESSION', 'TARGET_PATH_MISMATCH',
    }


def wait_for_loss(controller, watcher, timer):
    """Return a due attempt, STOP or a permanent block. Poll through backoff."""
    previous = None
    while True:
        status = watcher.tick()
        if status.state == SessionState.STOPPED:
            return TimerState.STOPPED
        if watcher.operator_reason or watcher.blocked_reason:
            print(status.diagnostic(), flush=True)
            return None
        if inventory_block(status, watcher):
            watcher.blocked_reason = 'INVENTORY_CONFLICT'
            print(status.diagnostic(), flush=True)
            return None
        ready = broker_ready(controller.permit)
        if controller.cancel.is_set():
            return TimerState.STOPPED
        if not ready:
            watcher.blocked_reason = 'BROKER_UNVERIFIED'
            print('TEST_ONLY RECOVERY_BLOCKED BROKER_UNVERIFIED NO_RETRY', flush=True)
            return None

        timing = timer.tick(status.state)
        if timing.state == TimerState.RECOVERY_LIMIT_REACHED:
            watcher.blocked_reason = 'RECOVERY_LIMIT_REACHED'
            print('TEST_ONLY RECOVERY_LIMIT_REACHED NO_RETRY', flush=True)
            return timing.state
        if status != previous:
            print(status.diagnostic(recovery_enabled=True), flush=True)
            if timing.state == TimerState.WAITING and timing.remaining > 0:
                print(
                    f'TEST_ONLY RECOVERY_WAIT REMAINING={timing.remaining:.1f}s '
                    f'IN_WINDOW={timing.attempts_in_window}', flush=True,
                )
            previous = status
        if timing.state == TimerState.DUE:
            return timing.state
        controller.cancel.wait(1.0)


def stopped_run():
    """Report a cooperative STOP in the repeated recovery path."""
    print('TEST_ONLY STOPPED NO_KILL NO_RETRY', flush=True)
    return 0


def run_repeated(controller, store, fence, authenticate):
    """Iterate verified groups without nesting launch or monitoring loops."""
    timer = RecoveryTimer(clock=controller.monitor.clock)
    print(
        f'TEST_ONLY RECOVERY_ARMED LIMIT={len(DELAYS)} '
        f'WINDOW={WINDOW_SECONDS}s', flush=True,
    )
    timer.authenticated()
    watcher = PassiveSession(controller, fence)
    while True:
        decision = wait_for_loss(controller, watcher, timer)
        if controller.cancel.is_set() or decision == TimerState.STOPPED:
            return stopped_run()
        if decision != TimerState.DUE:
            store.clear()
            print('TEST_ONLY PASSWORD_CLEARED SESSION_BLOCKED', flush=True)
            return watcher.run()

        next_controller = prepare_recovery(
            controller, watcher, store, fence, timer=timer,
        )
        if controller.cancel.is_set():
            return stopped_run()
        if next_controller is None:
            return 2
        result = launch.drive(next_controller, on_login=None)
        if controller.cancel.is_set():
            return stopped_run()
        if result != 0:
            return 2
        try:
            authenticate(next_controller)
        except RuntimeError as exc:
            if controller.cancel.is_set() and str(exc) == 'LGE_CONTEXT_LOST':
                return stopped_run()
            raise
        if controller.cancel.is_set():
            return stopped_run()
        controller = next_controller
        timer.authenticated()
        watcher = PassiveSession(controller, fence)
        print('TEST_ONLY RECOVERY_SUCCEEDED MONITORING_RESUMED', flush=True)
