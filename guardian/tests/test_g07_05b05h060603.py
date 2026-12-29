"""G07-05B-05H-06-06-03 TEST_ONLY. Replay Windows Paper I/O around JointRun.

Use fake native observations, startup and exchange, the real model, policy,
profile, permissions and temporary intents. Verify the dispatch boundary,
link uncertainty, identity changes and teardown. No real broker or Submit.
"""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian import lge_joint_paper_test_only as joint
from guardian.lge_joint_run_test_only import JointRun, Phase, Process

paper = joint.paper


def identity(pid, created):
    return Process(pid, created)


class BridgeTests(unittest.TestCase):
    """Run both generations with an immutable parent/GUI group."""

    def mock(self, obj, field, **kwargs):
        return self.enterContext(patch.object(obj, field, **kwargs))

    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.log = io.StringIO()
        self.enterContext(redirect_stdout(self.log))
        self.store = self.enterContext(paper.CredentialStore())
        self.fence = Mock()
        self.lge = Mock()
        self.fence.pending.return_value = False
        self.lge.pending.return_value = False
        self.group = Mock()
        self.group.parent.target = identity(121, 1)
        self.group.child.target = identity(122, 2)
        self.members = (self.group.child.target, self.group.parent.target)
        self.ui = Mock()
        self.ui.authenticated_window.return_value = (44, (77,))
        self.api = self.mock(paper, "WindowsAPI").return_value
        self.api.listener_pids.return_value = set()
        self.mock(paper, "WindowsIdentityAPI")
        self.mock(joint.link, "WindowsBackend")
        self.mock(joint.link, "LgeMonitor")
        self.mock(joint.link, "LgeGroupGuard", return_value=self.group)
        self.mock(joint.link, "LgeUIA", return_value=self.ui)
        self.ctx = self.mock(joint, "BrokerCoexistence").return_value
        self.ctx.lge_members = self.members
        self.mock(joint.time, "sleep", return_value=None)
        self.factory = self.mock(paper, "build_native_pair", side_effect=self.build)
        self.mock(paper, "RecoveryCycle", side_effect=self.make_cycle)
        self.spawn = self.mock(joint.subprocess, "Popen", side_effect=self.create)
        self.exchange = self.mock(paper.gateway_auth, "exchange_active", return_value=0)
        self.mock(joint.link, "PaperPermit", side_effect=self.permit)
        self.mock(joint.link, "LinkProbe", side_effect=self.probe)
        self.now = 0
        self.paths = {
            paper.GATEWAY: str(self.tmp / "ibgateway.exe"),
            paper.TWS: str(self.tmp / "tws.exe"),
            "LGE": "LGE.exe",
        }
        self.permission = paper.RecoveryPermission()
        self.lease = self.permission.enable()
        self.ctl = self.bridge(paper.GATEWAY)
        self.children = []
        self.change = lambda: None
        self.hook = lambda: None
        self.connected = False
        self.submission = True
        self.owned = True
        self.expected_adapter: Mock | None = None

    def bridge(self, profile):
        return joint.PaperBridge(
            profile,
            self.paths,
            self.fence,
            self.lge,
            self.store,
            self.permission,
            self.lease,
            self.tmp,
            clock=lambda: self.now,
        )

    def build(self, profile, paths, fence, store, permission, lease, **opts):
        self.assertIs(permission, self.permission)
        self.assertIs(lease, self.lease)
        self.assertIs(fence, self.fence)
        self.assertIs(store, self.store)
        self.assertTrue(opts["test_coexistence"])
        self.assertEqual(paths[profile], self.ctl.paper.path)
        self.io = opts
        backend = Mock(session_id=1)
        backend.context.lge_members = self.members
        adapter = Mock(ready_lge_members=self.members)
        adapter.launched_here.return_value = self.owned
        self.expected_adapter = adapter
        return backend, adapter

    def create(self, args, *, cwd, shell):
        self.assertFalse(shell)
        self.assertEqual(args, [self.ctl.paper.path])
        self.assertEqual(Path(cwd), Path(self.ctl.paper.path).parent)
        proc = Mock(args=args, pid=201 + len(self.children))
        proc.poll.return_value = None
        self.children.append(proc)
        return proc

    def permit(self, *_args):
        permit = Mock(return_value=True)
        permit.guard.target = self.guard.target
        return permit

    def probe(self, group, permit, _ui):
        self.assertIs(group, self.group)
        evidence = Mock(permit=permit)
        evidence.sample.return_value = SimpleNamespace(
            state="LGE_IB_LINK_OBSERVED" if self.connected else "LGE_LINK_UNVERIFIED",
            ui="UNAVAILABLE",
            tcp="ESTABLISHED",
        )
        return evidence

    def make_cycle(self, core, adapter, store, **kwargs):
        self.assertIs(adapter, self.expected_adapter)
        self.assertIs(store, self.store)
        self.assertEqual(core.profiles[self.ctl.profile].max_attempts, 1)
        self.assertEqual(core.intents[self.ctl.profile], paper.Intent.RUN)
        self.assertIs(kwargs["fence"], self.fence)
        self.guard = Mock()
        self.guard.api.read.return_value = self.guard.owner
        cycle = Mock(guard=self.guard)
        stage = 0

        def tick(*, authorize_submission):
            nonlocal stage
            self.assertTrue(authorize_submission)
            stage += 1
            if stage == 1:
                self.change()
                process = self.io["launcher"](
                    [self.ctl.paper.path],
                    cwd=str(self.tmp),
                    shell=False,
                )
                self.guard.target = identity(process.pid, process.pid + 10)
                self.guard.verify.return_value = self.guard.target
                return SimpleNamespace(auth=joint.AuthState.STARTING)
            if stage == 2:
                self.fence.pending.return_value = True
                self.hook()
                if self.submission:
                    self.io["exchange"](bytearray(b"fake"), Mock(), 120)
                return SimpleNamespace(auth=joint.AuthState.AUTHENTICATING)
            self.fence.pending.return_value = False
            return SimpleNamespace(auth=joint.AuthState.READY)

        cycle.tick.side_effect = tick
        return cycle

    def tearDown(self):
        self.ctl.stop()
        self.assertFalse(self.store.has_credentials(self.ctl.profile))
        for child in self.children:
            child.kill.assert_not_called()
            child.terminate.assert_not_called()

    def initial(self):
        view = self.ctl.start()
        self.ctl.run = JointRun(view, owned=True, clock=lambda: self.now)
        return view

    def loss(self):
        self.initial()
        self.children[0].poll.return_value = 0
        return self.ctl.run.poll(self.ctl.absent(self.ctl.run.broker))

    def test_gateway_recovery_preserves_lge(self):
        def pause(_seconds):
            self.children[-1].poll.return_value = 0

        self.assertEqual(joint.supervise(self.ctl, pause=pause), 2)
        self.assertEqual(self.ctl.launches, 2)
        self.assertEqual(self.ctl.submits, 2)
        self.assertIn("PAPER_RESTORED", self.log.getvalue())
        self.assertIn("BROKER_LIMIT_REACHED", self.log.getvalue())
        self.assertIn("LGE_PIDS=121,122", self.log.getvalue())
        self.assertEqual(self.ctl.run.lge_attempts, 0)
        self.assertEqual(self.ctl.run.broker_attempts, 1)

    def test_tws_recovery(self):
        self.ctl = self.bridge(paper.TWS)
        self.connected = True
        job = self.loss()
        view = self.ctl.start(job)
        decision = self.ctl.run.finish(
            job,
            view,
            launched=view.broker,
            authenticated=True,
        )
        self.assertEqual(decision.phase, Phase.MONITORING)
        self.assertEqual(self.ctl.run.pair, self.members[::-1])

    def test_link_requires_explicit_evidence(self):
        view = self.initial()
        self.assertIsNone(view.link_generation)
        self.assertEqual(self.ctl.run.poll(view).phase, Phase.LINK_UNVERIFIED)

    def test_stop_before_claim(self):
        job = self.loss()
        self.ctl.stop()
        with self.assertRaises(RuntimeError):
            self.ctl.start(job)
        self.spawn.assert_called_once()
        self.exchange.assert_called_once()

    def test_stop_while_monitoring(self):
        self.assertEqual(joint.supervise(self.ctl, pause=lambda _: self.ctl.stop()), 0)
        self.spawn.assert_called_once()
        self.assertFalse(self.ctl.run.secrets_available)

    def test_occupied_port_after_proposal(self):
        job = self.loss()
        self.api.listener_pids.return_value = {996}
        with self.assertRaisesRegex(RuntimeError, "PORT_CONFLICT"):
            self.ctl.start(job)
        self.spawn.assert_called_once()

    def test_foreign_broker_between_claim_and_spawn(self):
        job = self.loss()
        self.change = lambda: self.ctx.verify.configure_mock(
            side_effect=RuntimeError("BROKER_ALREADY_PRESENT"),
        )
        with self.assertRaises(RuntimeError):
            self.ctl.start(job)
        self.spawn.assert_called_once()

    def test_group_replaced_before_relaunch(self):
        job = self.loss()
        self.ctx.lge_members = (identity(121, 1), identity(122, 91))
        with self.assertRaisesRegex(RuntimeError, "GROUP_CHANGED"):
            self.ctl.start(job)
        self.spawn.assert_called_once()

    def test_group_changed_before_submit(self):
        def changed():
            self.ui.authenticated_window.return_value = (49, (81,))

        job = self.loss()
        self.hook = changed
        with self.assertRaisesRegex(RuntimeError, "MAIN_CHANGED"):
            self.ctl.start(job)
        self.assertTrue(self.fence.pending())
        self.exchange.assert_called_once()

    def test_no_preexisting_broker_adoption(self):
        self.owned = False
        with self.assertRaisesRegex(RuntimeError, "NOT_OWNED"):
            self.ctl.start()

    def test_lge_pending_before_launch(self):
        self.lge.pending.return_value = True
        with self.assertRaisesRegex(RuntimeError, "LGE_PENDING"):
            self.ctl.start()
        self.spawn.assert_not_called()

    def test_inherited_broker_pending(self):
        self.fence.pending.return_value = True
        with self.assertRaisesRegex(RuntimeError, "BROKER_PENDING"):
            self.ctl.start()
        self.spawn.assert_not_called()

    def test_old_handle_alive(self):
        self.initial()
        with self.assertRaisesRegex(RuntimeError, "EXIT_UNPROVEN"):
            self.ctl.absent(self.ctl.run.broker)

    def test_missing_submit_confirmation(self):
        self.submission = False
        with self.assertRaisesRegex(RuntimeError, "READY_UNVERIFIED"):
            self.ctl.start()

    def test_dispatch_not_repeatable(self):
        self.initial()
        with self.assertRaisesRegex(RuntimeError, "LAUNCH_DENIED"):
            self.io["launcher"]([self.ctl.paper.path], cwd=str(self.tmp), shell=False)
        self.spawn.assert_called_once()

    def test_direct_third_launch_denied(self):
        job = self.loss()
        self.ctl.start(job)
        with self.assertRaises(RuntimeError):
            self.ctl.start(job)
        self.assertEqual(self.spawn.call_count, 2)

    def test_invalid_profile_before_launch(self):
        with self.assertRaises(SystemExit):
            joint.parser_args(self.argv() + ["--profile", "LIVE"])
        self.spawn.assert_not_called()

    @staticmethod
    def argv():
        return [
            "--profile",
            "IB_GATEWAY",
            "--broker-path",
            r"C:\Jts\ibgateway.exe",
            "--lge-path",
            r"D:\LGE\LGE.exe",
            "--confirm-paper-ready",
            "--port",
            "4002",
        ]

    def test_default_preflight(self):
        args = joint.parser_args(self.argv())
        self.assertFalse(args.launch_and_recover_paper_once)
        self.assertFalse(args.allow_paper_submit)

    def test_partial_permission(self):
        for flag in ("--allow-paper-submit", "--launch-and-recover-paper-once"):
            with self.assertRaises(SystemExit):
                joint.parser_args(self.argv() + [flag])

    def test_disallow_other_port(self):
        with self.assertRaises(SystemExit):
            joint.parser_args(self.argv() + ["--port", "4001"])
