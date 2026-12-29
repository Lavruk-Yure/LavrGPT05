"""G07-05B-05H-06-06-03 TEST_ONLY. One owned Paper recovery around a live LGE.

Use the existing Paper native worker, profile fence and dispatch permission.
Start with the authenticated LGE group and both brokers closed. Never launch,
authenticate or stop LGE. Never connect to the broker API or send orders.
The operator opts into two broker generations. Default mode is preflight.
"""

import argparse
import getpass
import ntpath
import os
import subprocess
import sys
import tempfile
import time
import warnings
from pathlib import Path

from guardian import lge_ib_link_test_only as link
from guardian import paper_gui_acceptance as paper
from guardian.auth_state_machine import AuthState
from guardian.lge_joint_run_test_only import JointRun, Paper, Phase, Process, Snapshot
from guardian.lge_native_auth import fence_directory
from guardian.lge_passive_session_test_only import SessionState
from guardian.recovery_coexistence import BrokerCoexistence


def require(ok, reason):
    if not ok:
        raise RuntimeError(reason)


def stamp(target):
    return Process(target.pid, target.created)


def same_group(group, members):
    """Check full identities including creation time, user and session."""
    group.verify()
    expected = (group.parent.target, group.child.target)
    require(len(members) == 2 and set(members) == set(expected), 'GROUP_CHANGED')


def verify_owned(child, guard, path):
    """Match the live Popen handle to its pinned native identity."""
    require(child is not None and child.poll() is None, 'OWN_PROCESS_REQUIRED')
    require(guard is not None and guard.target.pid == child.pid, 'PID_CHANGED')
    require(ntpath.normcase(child.args[0]) == ntpath.normcase(path),
            'PATH_CHANGED')
    target = guard.verify()
    require(target == guard.target and child.poll() is None, 'GENERATION_CHANGED')
    return stamp(target)


class PaperBridge:
    """One foreground TEST_ONLY owner for the whole joint session."""

    def __init__(self, profile, paths, fence, lge_fence, store, permission, lease,
                 temp, *, clock=time.monotonic):
        self.profile = profile
        self.paths = paths
        self.paper = Paper(profile, 4002, paths[profile])
        self.fence = fence
        self.lge_fence = lge_fence
        self.store = store
        self.permission = permission
        self.lease = lease
        self.temp = temp
        self.clock = clock
        self.api = paper.WindowsAPI()
        self.identity = paper.WindowsIdentityAPI()
        self.backend = link.WindowsBackend(paths.values(), api=self.api)
        self.monitor = link.LgeMonitor(paths['LGE'], backend=self.backend)
        self.group = link.LgeGroupGuard(
            self.backend, self.monitor.path, api=self.monitor.api,
        )
        self.ui = link.LgeUIA(self.group)
        self.window = self.ui.authenticated_window()
        require(self.window is not None, 'MAIN_REQUIRED')
        self.pair = stamp(self.group.parent.target), stamp(self.group.child.target)
        self.child = None
        self.guard = None
        self.probe = None
        self.run = None
        self.stopped = False
        self.launches = 0
        self.submits = 0

    def stop(self):
        """Revoke dispatch while leaving the operator's processes alive."""
        if not self.stopped:
            self.stopped = True
            self.permission.stop()
            if self.run is not None:
                self.run.stop()

    def verify(self, *, clear=True):
        require(not self.stopped and not self.permission.fault, 'STOP_OR_FAULT')
        require(self.lge_fence.pending() is False, 'LGE_PENDING')
        if clear:
            require(self.fence.pending() is False, 'BROKER_PENDING')
        self.group.verify()
        require(self.ui.authenticated_window() == self.window, 'MAIN_CHANGED')
        self.group.verify()
        require(not self.stopped, 'STOP')

    def absent(self, previous=None):
        """Verify empty inventory, port and the former owned process handle."""
        self.verify()
        if previous is not None:
            require(self.child is not None and self.guard is not None, 'NO_OWNER')
            require(type(self.child.poll()) is int, 'EXIT_UNPROVEN')
            require(self.guard.api.read(self.guard.owner_pid) == self.guard.owner,
                    'OWNER_CHANGED')
            require(stamp(self.guard.target) == previous, 'STALE_EXIT')
        context = BrokerCoexistence(
            self.profile, self.paths, api=self.api, identity_api=self.identity,
            session_provider=paper.current_session_id,
        )
        context.verify()
        same_group(self.group, context.lge_members)
        require(not any(self.api.listener_pids(p) for p in (4001, 4002)),
                'PORT_CONFLICT')
        context.verify()
        self.verify()
        return Snapshot(
            self.paper, None, self.pair, SessionState.MONITORING,
            broker_exit=previous, port_free=True, inventory_ok=True,
            fences_clear=True, lge_ui=True,
        )

    def evidence(self):
        """Gather process and link evidence only for the current owned generation."""
        self.verify()
        generation = verify_owned(self.child, self.guard, self.paper.path)
        reading = self.probe.sample()
        require(reading.state != 'BROKER_UNVERIFIED', 'LISTENER_CHANGED')
        require(self.probe.permit.guard.target == self.guard.target, 'OWNER_CHANGED')
        require(not self.api.listener_pids(4001), 'PORT_CONFLICT')
        self.verify()
        verify_owned(self.child, self.guard, self.paper.path)
        linked = reading.state == 'LGE_IB_LINK_OBSERVED'
        return Snapshot(
            self.paper, generation, self.pair, SessionState.MONITORING,
            listener=True, paper_ui=True, inventory_ok=True, fences_clear=True,
            lge_ui=True, link_generation=generation if linked else None,
            link_pair=self.pair if linked else None,
        ), reading

    def start(self, ticket=None):
        """Create an isolated native generation with a hard single-dispatch gate."""
        old = self.run.broker if self.run is not None else None
        require(self.lease is not None and not self.stopped, 'LEASE_REQUIRED')
        require((ticket is None) == (old is None), 'TICKET_REQUIRED')
        index = 1 if old is None else 2
        require(self.launches == index - 1, 'GENERATION_SPENT')
        deadline = self.clock() + paper.AUTH_TIMEOUT + 100
        launched = None
        sent = False

        def check_time():
            require(self.clock() < deadline and not self.stopped, 'STOP_OR_TIMEOUT')

        def spawn(command, *, cwd, shell):
            nonlocal launched
            require(launched is None and shell is False and len(command) == 1
                    and Path(command[0]) == Path(self.paper.path)
                    and Path(cwd) == Path(self.paper.path).parent, 'LAUNCH_DENIED')
            fresh = self.absent(old)
            check_time()
            if ticket is not None:
                require(self.run.claim(ticket, fresh).phase == Phase.BUSY
                        and self.run.active is ticket, 'CLAIM_DENIED')
            check_time()
            require(self.lease is not None and not self.stopped, 'LEASE_REQUIRED')
            self.launches += 1
            launched = subprocess.Popen(command, cwd=cwd, shell=False)
            print(f'TEST_ONLY OWN_LAUNCH GEN={index} PID={launched.pid}', flush=True)
            return launched

        def exchange(frame, command, until):
            nonlocal sent
            try:
                check_time()
                self.verify(clear=False)
                require(not sent and self.fence.pending() is True, 'SUBMIT_DENIED')
                verify_owned(launched, cycle.guard, self.paper.path)
                same_group(self.group, backend.context.lge_members)
                if ticket is not None:
                    require(self.run.active is ticket, 'TICKET_REVOKED')
                check_time()
                require(not self.api.listener_pids(4001), 'PORT_CONFLICT')
                require(not self.api.listener_pids(4002), 'PORT_CONFLICT')
                sent = True
                self.submits += 1
            except BaseException:
                paper.wipe(frame)
                raise
            return paper.gateway_auth.exchange_active(frame, command, until)

        cfg = self.profile
        backend, adapter = paper.build_native_pair(
            cfg, self.paths, self.fence, self.store, self.permission, self.lease,
            api=self.api, identity_api=self.identity,
            session_provider=paper.current_session_id,
            launcher=spawn, exchange=exchange, runner=paper.run_worker,
            login_ready=(paper.gateway_login_ready if cfg == paper.GATEWAY
                         else paper.is_login_window),
            clock=self.clock, test_coexistence=True,
        )
        profiles = {cfg: paper.Profile(
            cfg, self.paper.path, enabled=True, auto_start=True, auto_recover=False,
            initial_intent=paper.Intent.RUN, missing_grace=3, startup_grace=90,
            max_attempts=1,
        )}
        core = paper.Guardian(
            profiles, paper.IntentStore(self.temp / f'run{index}.json', profiles),
            backend, backend.session_id, lambda *_args, **_kw: None, self.clock,
        )
        cycle = paper.RecoveryCycle(
            core, adapter, self.store, fence=self.fence, profile=cfg,
            auth_timeout=paper.AUTH_TIMEOUT,
        )
        last = None
        while True:
            check_time()
            self.verify(clear=False)
            if launched is None:
                self.absent(old)
            else:
                require(launched.poll() is None, 'STARTUP_EXIT')
            result = cycle.tick(authorize_submission=True)
            check_time()
            if result.auth != last:
                print(f'TEST_ONLY GEN={index} AUTH={result.auth}', flush=True)
                last = result.auth
            if result.auth == AuthState.READY:
                require(sent and self.fence.pending() is False, 'READY_UNVERIFIED')
                check_ready(adapter, cycle.guard, launched, self.paper.path, self.group)
                self.child, self.guard = launched, cycle.guard
                permit = link.PaperPermit(self.monitor, self.paper.path, 4002)
                self.probe = link.LinkProbe(self.group, permit, self.ui)
                view, _ = self.evidence()
                check_time()
                return view
            if result.auth in (AuthState.BLOCKED, AuthState.OPERATOR_REQUIRED,
                               AuthState.STOP, AuthState.WAIT_CREDENTIALS):
                raise RuntimeError('OPERATOR_REQUIRED')
            time.sleep(1.0)


def check_ready(adapter, guard, child, path, group):
    """Require a child launched here, fresh Paper UI and original LGE context."""
    verify_owned(child, guard, path)
    require(adapter.launched_here(guard) is True, 'NOT_OWNED')
    same_group(group, adapter.ready_lge_members)
    group.verify()


def supervise(io, *, pause=time.sleep, report=print):
    """Hold the original pair across exactly one confirmed Paper broker loss."""
    first = io.start()
    run = JointRun(first, owned=True, clock=io.clock)
    io.run = run
    previous = None
    report(f'TEST_ONLY OWN_READY PID={first.broker.pid} LGE_PIDS='
           f'{first.pair[0].pid},{first.pair[1].pid} LIMIT=1')
    try:
        while True:
            if io.stopped:
                return 0
            pause(1.0)
            if io.stopped:
                return 0
            if io.child.poll() is None:
                view, evidence = io.evidence()
                decision = run.poll(view)
                if decision.phase not in (Phase.MONITORING, Phase.LINK_UNVERIFIED):
                    raise RuntimeError('MONITOR_BLOCKED')
                status = decision.phase, evidence.state, evidence.tcp
                if status != previous:
                    report(f'TEST_ONLY {decision.phase} TCP={evidence.tcp} '
                           f'IB_UI={evidence.ui} LGE_PRESERVED')
                    previous = status
                continue
            absent = io.absent(run.broker)
            job = run.poll(absent)
            if job.phase != Phase.BROKER:
                report(f'TEST_ONLY BLOCKED {job.reason} NO_RETRY')
                return 2
            report('TEST_ONLY BROKER_RECOVERY 1/1 LGE_PRESERVE')
            fresh = io.start(job)
            decision = run.finish(
                job, fresh, launched=stamp(io.guard.target), authenticated=True,
            )
            require(decision.phase in (Phase.MONITORING, Phase.LINK_UNVERIFIED),
                    'RECOVERY_UNVERIFIED')
            report(f'TEST_ONLY PAPER_RESTORED PID={fresh.broker.pid} '
                   f'LGE_PIDS={fresh.pair[0].pid},{fresh.pair[1].pid} '
                   f'LINK={decision.phase} NO_MORE_RECOVERY')
            previous = None
    finally:
        run.stop()


def parser_args(argv):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument('--profile', required=True, choices=(paper.GATEWAY, paper.TWS))
    parser.add_argument('--broker-path', required=True)
    parser.add_argument('--lge-path', required=True)
    parser.add_argument('--port', required=True, type=int, choices=(4002,))
    parser.add_argument('--confirm-paper-ready', required=True, action='store_true')
    parser.add_argument('--launch-and-recover-paper-once', action='store_true')
    parser.add_argument('--allow-paper-submit', action='store_true')
    args = parser.parse_args(argv)
    if (not Path(args.broker_path).is_absolute()
            or not Path(args.lge_path).is_absolute()):
        parser.error('Absolute paths required')
    if args.launch_and_recover_paper_once != args.allow_paper_submit:
        parser.error('Both explicit active flags are required')
    return args


def main(argv=None):
    args = parser_args(argv)
    if os.name != 'nt' or getattr(sys, 'frozen', False):
        return 2
    profile = args.profile
    paths = {paper.GATEWAY: r'C:\Jts\ibgateway\1050\ibgateway.exe',
             paper.TWS: r'C:\Jts\tws.exe', 'LGE': args.lge_path}
    paths[profile] = args.broker_path
    permission = paper.RecoveryPermission()
    try:
        require(paper.current_session_id() > 0, 'INTERACTIVE_SESSION_REQUIRED')
        paths = paper.checked_paths(profile, paths)
        require(Path(args.lge_path).is_file(), 'LGE_PATH_INVALID')
        with (
            paper.broker_slot(),
            paper.InstanceLock(paper.gateway_auth.fence_directory().parent
                               / 'paper_gui_acceptance.lock'),
            paper.InstanceLock(Path(os.environ['LOCALAPPDATA']) / 'LGEGuardian'
                               / 'H04_TEST_ONLY.lock'),
            paper.AuthFence(paper.fence_directory(profile)) as broker,
            paper.AuthFence(fence_directory()) as lge,
            paper.CredentialStore() as store,
            tempfile.TemporaryDirectory(prefix='joint-paper-') as tmp,
        ):
            require(not broker.pending() and not lge.pending(), 'PENDING')
            if args.launch_and_recover_paper_once:
                require(sys.stdin is sys.__stdin__ and sys.stdin.isatty(),
                        'TTY_REQUIRED')
                lease = permission.enable()
                require(lease is not None, 'LEASE_REQUIRED')
            else:
                lease = None
            io = PaperBridge(profile, paths, broker, lge, store, permission, lease,
                             Path(tmp))
            try:
                io.absent()
                if lease is None:
                    print('TEST_ONLY PREFLIGHT_PASS NO_LAUNCH NO_SUBMIT')
                    return 0
                with warnings.catch_warnings():
                    warnings.simplefilter('error', getpass.GetPassWarning)
                    user = bytearray(getpass.getpass('Paper user (hidden): '), 'utf8')
                    try:
                        secret = bytearray(getpass.getpass('Paper password: '), 'utf8')
                        try:
                            store.put(profile, user, secret)
                        finally:
                            paper.wipe(secret)
                    finally:
                        paper.wipe(user)
                return supervise(io)
            finally:
                io.stop()
                store.clear(profile)
                print(f'TEST_ONLY RUN_END LAUNCHES={io.launches} SUBMITS={io.submits} '
                      f'PENDING={broker.pending()} NO_KILL', flush=True)
    except KeyboardInterrupt:
        print('TEST_ONLY STOPPED NO_KILL NO_RETRY')
        return 130
    except Exception as exc:  # noqa: BLE001
        code = str(exc) if type(exc) is RuntimeError and str(exc) in {
            'PENDING', 'LGE_PENDING', 'MAIN_REQUIRED', 'MAIN_CHANGED', 'GROUP_CHANGED',
            'BROKER_ALREADY_PRESENT', 'BROKER_CONTEXT_CONFLICT', 'PORT_CONFLICT',
            'LGE_GROUP_INVALID', 'LGE_WINDOW_AMBIGUOUS', 'OPERATOR_REQUIRED',
            'LGE_PATH_INVALID', 'STOP_OR_TIMEOUT', 'READY_UNVERIFIED', 'STARTUP_EXIT',
            'LISTENER_CHANGED', 'OWNER_CHANGED', 'EXIT_UNPROVEN', 'CLAIM_DENIED',
        } else type(exc).__name__
        print(f'TEST_ONLY BLOCKED {code} NO_RETRY', flush=True)
        return 2


if __name__ == '__main__':
    sys.exit(main())
