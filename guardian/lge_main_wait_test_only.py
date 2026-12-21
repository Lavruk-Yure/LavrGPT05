"""H05 FIX02 TEST_ONLY. Passive HWND transition after a single Submit."""
import time


TRANSITION_SECONDS = 75.0
WINDOW_TRANSIENT = frozenset({'LGE_WINDOW_AMBIGUOUS', 'LGE_WINDOW_CHANGED'})


def wait_new_window(guard, previous, check, *, clock=time.monotonic, pause=time.sleep):
    """Never accept a login HWND, an unstable handle or an expired observation."""
    start = clock()
    deadline = start + TRANSITION_SECONDS
    candidate = None
    last = None
    report_at = start
    while clock() < deadline:
        check()
        try:
            hwnd = guard.window()
        except RuntimeError as exc:
            if str(exc) not in WINDOW_TRANSIENT:
                raise
            hwnd = None
            reason = str(exc)
        else:
            if not isinstance(hwnd, int) or hwnd <= 0:
                raise RuntimeError('LGE_WINDOW_INVALID')
            reason = 'LOGIN_HWND' if hwnd == previous else 'NEW_HWND'
        check()
        now = clock()
        if now >= deadline:
            break
        if reason == 'NEW_HWND' and candidate == hwnd:
            print(f'TEST_ONLY HWND_STABLE T={now - start:.2f}', flush=True)
            return hwnd
        candidate = hwnd if reason == 'NEW_HWND' else None
        if reason != last or now >= report_at:
            print(f'TEST_ONLY WAIT_MAIN HWND_STATE={reason} T={now - start:.2f}',
                  flush=True)
            last = reason
            report_at = now + 5
        pause(min(0.3, deadline - now))
    print('TEST_ONLY MAIN_WINDOW_TIMEOUT NO_RETRY', flush=True)
    raise RuntimeError('LGE_AUTH_OUTCOME_UNKNOWN')
