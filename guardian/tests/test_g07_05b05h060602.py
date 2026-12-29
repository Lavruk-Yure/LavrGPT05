"""G07-05B-05H-06-06-02 TEST_ONLY. Joint Paper RUN under synthetic time.

Replay process generations, loss, verified UI, STOP and stale callbacks.
Assert serialized claims and rolling quotas without native actions or accounts.
"""

import unittest
from dataclasses import replace

from guardian.lge_joint_run_test_only import (
    JointRun, Paper, Phase, Process, SessionState, Snapshot,
)


class JointTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.ib = Process(51, 1)
        self.new = Process(52, 10)
        self.pair = (Process(71, 2), Process(72, 3))
        self.base = Snapshot(
            Paper('IB_GATEWAY', 4002, 'ibgateway.exe'), self.ib, self.pair,
            SessionState.MONITORING, listener=True, paper_ui=True,
            inventory_ok=True, fences_clear=True, lge_ui=True, link_generation=self.ib,
        )
        self.base = replace(self.base, link_pair=self.pair)
        self.run_owner = self.owner()
        self.down = self.exit_view(self.base)
        self.lost = self.loss_view(self.base)

    def owner(self, owned=True):
        return JointRun(self.base, owned=owned, clock=lambda: self.now)

    @staticmethod
    def exit_view(v):
        return replace(v, broker=None, listener=False, broker_exit=v.broker,
                       port_free=True, paper_ui=False, link_generation=None)

    @staticmethod
    def loss_view(v):
        return replace(v, pair=None, state=SessionState.RECOVERY_REQUIRED,
                       parent_exit=v.pair[0], lge_ui=False, link_generation=None)

    def reserve(self, view, phase):
        job = self.run_owner.poll(view)
        self.assertEqual(job.phase, phase)
        self.assertEqual(self.run_owner.claim(job, view).phase, Phase.BUSY)
        return job

    def complete(self, job, view, target):
        return self.run_owner.finish(job, view, launched=target, authenticated=True)

    def test_same_lge_survives(self):
        job = self.reserve(self.down, Phase.BROKER)
        view = replace(self.base, broker=self.new)
        result = self.complete(job, view, self.new)
        self.assertEqual(result.phase, Phase.LINK_UNVERIFIED)
        self.assertEqual(self.run_owner.pair, self.pair)
        self.assertEqual(self.run_owner.lge_attempts, 0)
        linked = replace(view, link_generation=self.new)
        self.assertEqual(self.run_owner.poll(linked).phase, Phase.MONITORING)
        self.assertEqual(self.run_owner.poll(self.exit_view(linked)).reason,
                         'BROKER_LIMIT_REACHED')

    def test_both_missing_broker_first(self):
        both = self.exit_view(self.lost)
        job = self.reserve(both, Phase.BROKER)
        self.now = 35
        self.assertEqual(self.run_owner.poll(both).phase, Phase.BUSY)
        self.assertEqual(self.run_owner.lge_attempts, 0)
        ready = replace(self.lost, broker=self.new)
        result = self.complete(job, ready, self.new)
        self.assertEqual(result.phase, Phase.LGE)
        self.assertEqual(self.run_owner.claim(result, ready).phase, Phase.BUSY)
        self.assertEqual(self.run_owner.lge_attempts, 1)

    def test_external_broker(self):
        self.assertEqual(self.owner(False).poll(self.down).phase, Phase.BLOCKED)

    def test_tws_owned(self):
        self.base = replace(self.base, paper=Paper('TWS', 4002, 'tws.exe'))
        self.run_owner = self.owner()
        self.reserve(self.exit_view(self.base), Phase.BROKER)

    def test_broker_evidence(self):
        for view in (
            replace(self.base, listener=False), replace(self.base, paper_ui=False),
            replace(self.base, broker=replace(self.ib, created=99)),
            replace(self.base, broker=self.new), replace(self.down, port_free=False),
            replace(self.down, broker_exit=None), replace(self.down, listener=True),
            replace(self.down, inventory_ok=False),
            replace(self.down, fences_clear=False),
            replace(self.down, paper=replace(self.base.paper, port=4001)),
        ):
            with self.subTest(view=view):
                run = self.owner()
                self.assertEqual(run.poll(view).phase, Phase.BLOCKED)
                self.assertFalse(run.secrets_available)
                self.assertEqual(run.poll(self.base).phase, Phase.BLOCKED)
                self.assertEqual(run.broker_attempts, 0)

    def test_foreign_pair(self):
        changed = replace(self.base, pair=(Process(71, 2), Process(72, 42)))
        self.assertEqual(self.run_owner.poll(changed).phase, Phase.BLOCKED)

    def test_exited_parent_required(self):
        view = replace(self.lost, parent_exit=None)
        self.assertEqual(self.run_owner.poll(view).phase, Phase.BLOCKED)

    def test_reappeared_group(self):
        self.run_owner.poll(self.lost)
        self.assertEqual(self.run_owner.poll(self.base).phase, Phase.BLOCKED)

    def test_grace_does_not_grant(self):
        view = replace(self.lost, state=SessionState.RESTART_WAIT)
        self.run_owner.poll(view)
        self.now = 20
        self.assertEqual(self.run_owner.poll(view).phase, Phase.WAIT)
        self.assertEqual(self.run_owner.poll(self.lost).phase, Phase.LGE)

    def test_old_proposal_invalidated_by_exit(self):
        self.run_owner.poll(self.lost)
        self.now = 10
        job = self.run_owner.poll(self.lost)
        result = self.run_owner.claim(job, self.exit_view(self.lost))
        self.assertEqual(result.reason, 'REPLAN')
        self.assertEqual(self.run_owner.lge_attempts, 0)
        self.assertEqual(self.run_owner.broker_attempts, 0)

    def test_ticket_not_transferable(self):
        foreign = self.owner().poll(self.down)
        job = self.run_owner.poll(self.down)
        denied = self.run_owner.claim(foreign, self.down)
        self.assertEqual(denied.reason, 'STALE_TICKET')
        self.assertEqual(self.run_owner.claim(job, self.down).phase, Phase.BUSY)
        self.assertEqual(self.run_owner.claim(job, self.down).reason, 'STALE_TICKET')
        self.assertEqual(self.run_owner.broker_attempts, 1)

    def test_stop_before_claim(self):
        job = self.run_owner.poll(self.down)
        result = self.run_owner.claim(job, replace(self.down, stop=True))
        self.assertEqual(result.phase, Phase.STOPPED)
        self.assertEqual(self.run_owner.broker_attempts, 0)

    def test_stop_after_claim(self):
        job = self.reserve(self.down, Phase.BROKER)
        self.run_owner.stop()
        self.assertEqual(self.complete(job, self.base, self.new).phase, Phase.STOPPED)
        self.assertFalse(self.run_owner.secrets_available)

    def test_pending_after_claim(self):
        job = self.reserve(self.down, Phase.BROKER)
        result = self.complete(job, replace(self.base, fences_clear=False), self.new)
        self.assertEqual(result.phase, Phase.BLOCKED)
        self.assertEqual(self.run_owner.poll(self.base).phase, Phase.BLOCKED)

    def test_failed_login_latched(self):
        job = self.reserve(self.down, Phase.BROKER)
        result = self.run_owner.finish(
            job, self.base, launched=self.new, authenticated=False,
        )
        self.assertEqual(result.phase, Phase.BLOCKED)
        self.assertEqual(self.run_owner.poll(self.down).phase, Phase.BLOCKED)

    def test_unknown_state_wait(self):
        for state in (SessionState.DEGRADED, SessionState.UNKNOWN):
            self.assertEqual(self.run_owner.poll(
                replace(self.down, state=state),
            ).phase, Phase.WAIT)

    def test_lge_login_loses_broker(self):
        self.run_owner.poll(self.lost)
        self.now = 10
        job = self.reserve(self.lost, Phase.LGE)
        result = self.run_owner.poll(self.exit_view(self.lost))
        self.assertEqual(result.reason, 'BROKER_LOST_DURING_LOGIN')
        self.assertEqual(self.complete(job, self.base, self.ib).phase, Phase.BLOCKED)

    def test_wrong_launch_handle(self):
        job = self.reserve(self.down, Phase.BROKER)
        self.assertEqual(self.complete(
            job, replace(self.base, broker=self.new), Process(52, 12),
        ).phase, Phase.BLOCKED)

    def test_backwards_clock(self):
        self.run_owner.poll(self.base)
        self.now = -1
        self.assertEqual(self.run_owner.poll(self.base).reason, 'CLOCK_INVALID')

    def test_rolling_quota_survives_broker_change(self):
        current = self.base
        for index, delay in enumerate((10, 30, 60)):
            lost = self.loss_view(current)
            self.assertEqual(self.run_owner.poll(lost).remaining, delay)
            self.now += delay
            job = self.reserve(lost, Phase.LGE)
            parent = Process(101 + index * 2, 100 + index * 2)
            child = Process(parent.pid + 1, parent.created + 1)
            current = replace(current, pair=(parent, child), link_pair=(parent, child))
            done = self.complete(job, current, parent)
            self.assertEqual(done.phase, Phase.MONITORING)
            self.assertEqual(self.complete(job, current, parent).reason, 'STALE_RESULT')
            if index == 0:
                job = self.reserve(self.exit_view(current), Phase.BROKER)
                current = replace(current, broker=self.new, link_generation=self.new)
                self.complete(job, current, self.new)
        result = self.run_owner.poll(self.loss_view(current))
        self.assertEqual(result.reason, 'RECOVERY_LIMIT_REACHED')
        self.assertEqual(self.run_owner.lge_attempts, 3)
        self.now += 901
        self.assertEqual(self.run_owner.poll(current).phase, Phase.BLOCKED)

    def test_stop_during_absence(self):
        self.run_owner.poll(self.lost)
        self.now = 10
        self.assertEqual(self.run_owner.poll(replace(
            self.lost, state=SessionState.STOPPED,
        )).phase, Phase.STOPPED)
        self.assertEqual(self.run_owner.lge_attempts, 0)

    def test_failed_preflight_cannot_be_reused(self):
        job = self.run_owner.poll(self.down)
        bad = replace(self.down, fences_clear=False)
        self.assertEqual(self.run_owner.claim(job, bad).phase, Phase.BLOCKED)
        self.assertEqual(self.run_owner.claim(job, self.down).phase, Phase.BLOCKED)

    def test_block_on_group_change_while_busy(self):
        self.reserve(self.down, Phase.BROKER)
        self.assertEqual(self.run_owner.poll(self.exit_view(self.lost)).phase,
                         Phase.BLOCKED)

    def test_stop_after_lge_claim(self):
        self.run_owner.poll(self.lost)
        self.now = 10
        job = self.reserve(self.lost, Phase.LGE)
        self.run_owner.stop()
        self.assertEqual(self.complete(job, self.base, self.ib).phase, Phase.STOPPED)
        self.assertEqual(self.run_owner.lge_attempts, 1)

    def test_reused_pid_with_verified_new_birth(self):
        job = self.reserve(self.down, Phase.BROKER)
        new = replace(self.ib, created=96)
        self.assertEqual(self.complete(
            job, replace(self.base, broker=new), new,
        ).phase, Phase.LINK_UNVERIFIED)

    def test_no_manual_adoption_after_exit(self):
        self.run_owner.poll(self.down)
        self.assertEqual(self.run_owner.poll(self.base).phase, Phase.BLOCKED)

    def test_lge_limit_before_broker_recovery(self):
        view = self.base
        for delay in (10, 30, 60):
            loss = self.loss_view(view)
            self.run_owner.poll(loss)
            self.now += delay
            job = self.reserve(loss, Phase.LGE)
            parent = Process(73, self.now)
            view = replace(view, pair=(parent, Process(74, self.now + 1)))
            self.complete(job, view, parent)
        decision = self.run_owner.poll(self.exit_view(self.loss_view(view)))
        self.assertEqual(decision.phase, Phase.BLOCKED)
        self.assertEqual(self.run_owner.broker_attempts, 0)

    def test_stale_link_after_lge_restart(self):
        self.run_owner.poll(self.lost)
        self.now = 10
        job = self.reserve(self.lost, Phase.LGE)
        group = (Process(75, 12), Process(76, 13))
        fresh = replace(self.base, pair=group)
        self.assertEqual(self.complete(job, fresh, group[0]).phase,
                         Phase.LINK_UNVERIFIED)
        self.assertEqual(self.run_owner.poll(
            replace(fresh, link_pair=group),
        ).phase, Phase.MONITORING)

    def test_timeout_then_late_success(self):
        job = self.reserve(self.down, Phase.BROKER)
        self.assertEqual(self.run_owner.abort(job).phase, Phase.BLOCKED)
        view = replace(self.base, broker=self.new)
        self.assertEqual(self.complete(job, view, self.new).phase, Phase.BLOCKED)

    def test_stale_abort_while_next_action_active(self):
        job = self.reserve(self.down, Phase.BROKER)
        view = replace(self.base, broker=self.new)
        self.complete(job, view, self.new)
        loss = self.loss_view(view)
        self.run_owner.poll(loss)
        self.now = 10
        current = self.reserve(loss, Phase.LGE)
        self.assertEqual(self.run_owner.abort(job).reason, 'STALE_RESULT')
        self.assertIs(self.run_owner.active, current)

    def test_invalid_clock(self):
        for now in (float('nan'), float('inf')):
            run = self.owner()
            self.now = now
            self.assertEqual(run.poll(self.down).reason, 'CLOCK_INVALID')

    def test_invalid_initial_context(self):
        for initial in (
            replace(self.base, fences_clear=False),
            replace(self.base, inventory_ok=False),
            replace(self.base, broker=self.pair[0]), replace(self.base, stop=True),
            replace(self.base, paper=replace(self.base.paper, profile='LIVE')),
        ):
            with self.assertRaises(ValueError):
                JointRun(initial, owned=True)

    def test_stop_overrides_pending(self):
        view = replace(self.base, stop=True, fences_clear=False)
        self.assertEqual(self.run_owner.poll(view).phase, Phase.STOPPED)

    def test_duplicate_result_rejected_after_abort(self):
        self.run_owner.stop()
        self.assertEqual(self.run_owner.abort(None).phase, Phase.STOPPED)

    def test_wait_and_busy_reason_text(self):
        waiting = self.run_owner.poll(self.lost)
        self.assertEqual(waiting.reason, 'RECOVERY_REQUIRED')
        self.now = 10
        job = self.run_owner.poll(self.lost)
        busy = self.run_owner.claim(job, self.lost)
        self.assertEqual(busy.reason, 'RECOVER_LGE')

    def test_no_ticket_cannot_abort_active_broker(self):
        job = self.reserve(self.down, Phase.BROKER)
        self.assertEqual(self.run_owner.abort(None).reason, 'STALE_RESULT')
        self.assertIs(self.run_owner.active, job)
