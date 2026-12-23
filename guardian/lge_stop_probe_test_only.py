"""G07-05B-05H-06-05-04 FIX01 TEST_ONLY. Deterministic Windows STOP probe.

Delegate to the existing Paper login CLI. Request a cooperative STOP in a
specified phase of the first recovery, using the real controller's Event.
No artificial sleep, native process termination or credential interception.
Normal login CLI behavior is untouched. This probe is for manual acceptance.
"""

import argparse
import sys
from contextlib import contextmanager
from enum import StrEnum
from unittest.mock import patch

from guardian import lge_login_test_only as login


class StopStage(StrEnum):
    """Recovery phases at which the probe can request STOP."""

    WAIT_GROUP = 'WAIT_GROUP'
    WAIT_LOGIN = 'WAIT_LOGIN'
    WAIT_MAIN = 'WAIT_MAIN'


class RecoveryStopProbe:
    """Scope the injected STOP to a controller created for recovery."""

    def __init__(self, stage: StopStage):
        self.stage = stage
        self.recovered = None
        self.triggered = False

    def stop(self, controller):
        """Request the normal cooperative STOP at the observed phase."""
        if self.triggered or controller is not self.recovered:
            return
        self.triggered = True
        print(f'TEST_ONLY STOP_PROBE_TRIGGERED STAGE={self.stage}', flush=True)
        controller.stop()

    @contextmanager
    def install(self):
        """Install temporary hooks for the recovery and native observation."""
        launch = login.launch
        original_make = launch.make_controller
        original_tick = launch.ControlledLaunch.tick
        original_wait = login.wait_new_window

        def make(*args, **kwargs):
            controller = original_make(*args, **kwargs)
            if kwargs.get('previous') is not None and self.recovered is None:
                self.recovered = controller
            return controller

        def tick(controller):
            state = original_tick(controller)
            if (controller is self.recovered
                    and state.value == self.stage.value
                    and self.stage in (StopStage.WAIT_GROUP, StopStage.WAIT_LOGIN)):
                self.stop(controller)
            return state

        def wait_main(guard, previous, check, **kwargs):
            controller = self.recovered
            if (self.stage != StopStage.WAIT_MAIN or controller is None
                    or guard is not controller.guard):
                return original_wait(guard, previous, check, **kwargs)

            checks = 0

            def stop_after_observation():
                nonlocal checks
                check()
                checks += 1
                if checks == 2:
                    # The first native window observation has just returned.
                    self.stop(controller)
                    check()  # Normal LoginSession cancellation path.

            return original_wait(guard, previous, stop_after_observation, **kwargs)

        with (
            patch.object(launch, 'make_controller', side_effect=make),
            patch.object(launch.ControlledLaunch, 'tick', tick),
            patch.object(login, 'wait_new_window', side_effect=wait_main),
        ):
            yield


def main(argv=None):
    """Parse the probe option and forward all remaining options unchanged."""
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False, add_help=False,
    )
    parser.add_argument('--stop-at-recovery-stage', required=True,
                        type=StopStage, choices=list(StopStage))
    args, remaining = parser.parse_known_args(argv)
    if '--recover-multiple-test-only' not in remaining:
        parser.error('--recover-multiple-test-only is required for this probe')
    probe = RecoveryStopProbe(args.stop_at_recovery_stage)
    print(f'TEST_ONLY STOP_PROBE_ARMED STAGE={probe.stage}', flush=True)
    with probe.install():
        code = login.main(remaining)
    if probe.triggered and code == 0:
        print('TEST_ONLY STOP_PROBE_PASS', flush=True)
        return 0
    print('TEST_ONLY STOP_PROBE_INCOMPLETE', flush=True)
    return code if code != 0 else 2


if __name__ == '__main__':
    sys.exit(main())
