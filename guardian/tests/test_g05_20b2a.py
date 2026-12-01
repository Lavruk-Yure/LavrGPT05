"""G05-20B2A: native adapter contract and isolated worker timeout."""

import os
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

from guardian.auth_state_machine import Observation
from guardian.guardian_credentials import CredentialStore
from guardian.native_recovery import (
    NativeRecoveryAdapter,
    observe_window,
    run_worker,
)
from guardian.process_identity import NativeIdentity
from guardian.process_monitor import ProcessIdentity
from guardian.tests.test_g05_19 import sample_hits
from guardian.tests.test_g05_20 import PATH


class WorkerTests(unittest.TestCase):
    def test_real_worker_protocol(self):
        result = run_worker([sys.executable, "-c", "print('CONNECTED')"])
        self.assertEqual(result, Observation.CONNECTED)

    def test_actual_worker_timeout(self):
        with self.assertRaisesRegex(RuntimeError, "JAB_WORKER_TIMEOUT"):
            run_worker(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                timeout=0.5,
            )

    def test_worker_failure(self):
        with patch("guardian.native_recovery.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 2, b"UNKNOWN")
            with self.assertRaisesRegex(RuntimeError, "JAB_WORKER_FAILED"):
                run_worker(["dummy"])

    def test_extra_output_is_rejected(self):
        with patch("guardian.native_recovery.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, b"CONNECTED\nx")
            with self.assertRaisesRegex(RuntimeError, "JAB_WORKER_PROTOCOL"):
                run_worker(["dummy"])


class AdapterTests(unittest.TestCase):
    def setUp(self):
        self.owner = NativeIdentity(os.getpid(), sys.executable, 2, 11, b"test-sid")
        self.target = NativeIdentity(42, PATH, 2, 12, b"test-sid")
        self.api = Mock()
        self.api.read.side_effect = self.read_identity
        self.backend = Mock(session_id=2, children=[])
        self.backend.snapshot.return_value = [ProcessIdentity(42, PATH, 2)]
        self.fence = Mock()
        self.fence.pending.return_value = False
        self.runner = Mock(return_value=Observation.CONNECTED)
        self.adapter = NativeRecoveryAdapter(
            self.backend,
            PATH,
            self.fence,
            api=self.api,
            runner=self.runner,
        )

    def read_identity(self, pid):
        if pid == self.owner.pid:
            return self.owner
        if pid == self.target.pid:
            return self.target
        raise OSError("missing")

    def test_observation_and_no_secrets_in_command(self):
        guard = self.adapter.bind(42)
        self.assertEqual(self.adapter.observe(guard), Observation.CONNECTED)
        command = self.runner.call_args.args[0]
        self.assertIn("--owner-created", command)
        self.assertIn("--created", command)
        self.assertNotIn("test-sid", str(command))
        self.backend.start.assert_not_called()

    def test_external_process_is_not_owned(self):
        self.assertFalse(self.adapter.launched_here(self.adapter.bind(42)))

    def test_live_child_handle_required(self):
        guard = self.adapter.bind(42)
        child = Mock(pid=42, args=[PATH])
        child.poll.return_value = None
        self.backend.children = [child]
        self.assertTrue(self.adapter.launched_here(guard))
        child.poll.return_value = 0
        self.assertFalse(self.adapter.launched_here(guard))

    def test_duplicate_child_evidence_rejected(self):
        child = Mock(pid=42, args=[PATH])
        child.poll.return_value = None
        self.backend.children = [child, child]
        self.assertFalse(self.adapter.launched_here(self.adapter.bind(42)))

    def test_replaced_pid_blocks_observation(self):
        guard = self.adapter.bind(42)
        self.target = NativeIdentity(42, PATH, 2, 99, b"test-sid")
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            self.adapter.observe(guard)
        self.runner.assert_not_called()

    def test_identity_rechecked_after_worker(self):
        guard = self.adapter.bind(42)

        def replace_target(_command):
            self.target = NativeIdentity(42, PATH, 2, 99, b"test-sid")
            return Observation.CONNECTED

        self.runner.side_effect = replace_target
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            self.adapter.observe(guard)

    def test_submit_is_disabled(self):
        guard = self.adapter.bind(42)
        with CredentialStore() as store:
            with self.assertRaisesRegex(RuntimeError, "NATIVE_SUBMISSION"):
                self.adapter.submit(guard, store)
        self.runner.assert_not_called()

    def test_closed_fence_rejects_adapter(self):
        self.fence.pending.side_effect = RuntimeError("FENCE_UNAVAILABLE")
        with self.assertRaisesRegex(RuntimeError, "FENCE_UNAVAILABLE"):
            NativeRecoveryAdapter(self.backend, PATH, self.fence, api=self.api)

    def test_ready_window_is_read_only(self):
        guard = self.adapter.bind(42)
        bridge = Mock()
        bridge.root.return_value = (1, 1)
        self.backend.listener_status.side_effect = lambda port, _pid: (
            "LISTENING_OWNED" if port == 4002 else "NOT_LISTENING"
        )
        with patch(
            "guardian.native_recovery.probe_tree", return_value=(92, sample_hits())
        ):
            result = observe_window(self.backend, guard, PATH, 100, bridge, Mock())
        self.assertEqual(result, Observation.CONNECTED)
        bridge.write.assert_not_called()
        bridge.click.assert_not_called()

    def test_login_is_only_observed(self):
        guard = self.adapter.bind(42)
        bridge = Mock()
        bridge.root.return_value = (1, 1)
        self.backend.listener_status.return_value = "NOT_LISTENING"
        hits = [((0,), "push button", "paper log in", None, False, True)]

        def invoke_check(_api, _vm, _root, *, on_controls):
            on_controls({}, {"test": 1})

        with (
            patch("guardian.native_recovery.probe_tree", return_value=(1, hits)),
            patch("guardian.native_recovery.discover", side_effect=invoke_check),
            patch("guardian.native_recovery.preflight") as check,
        ):
            result = observe_window(self.backend, guard, PATH, 100, bridge, Mock())
        self.assertEqual(result, Observation.LOGIN)
        check.assert_called_once()
        bridge.write.assert_not_called()
        bridge.click.assert_not_called()

    def test_login_preflight_failure_blocks(self):
        guard = self.adapter.bind(42)
        bridge = Mock()
        bridge.root.return_value = (1, 1)
        self.backend.listener_status.return_value = "NOT_LISTENING"
        hits = [((0,), "push button", "paper log in", None, False, True)]
        with (
            patch("guardian.native_recovery.probe_tree", return_value=(1, hits)),
            patch(
                "guardian.native_recovery.discover",
                side_effect=RuntimeError("PAPER_MODE_REQUIRED"),
            ),
        ):
            with self.assertRaisesRegex(RuntimeError, "PAPER_MODE_REQUIRED"):
                observe_window(self.backend, guard, PATH, 100, bridge, Mock())
        bridge.write.assert_not_called()
        bridge.click.assert_not_called()

    def test_live_port_blocks_even_with_ready_labels(self):
        guard = self.adapter.bind(42)
        bridge = Mock()
        bridge.root.return_value = (1, 1)
        self.backend.listener_status.return_value = "LISTENING_OWNED"
        with patch(
            "guardian.native_recovery.probe_tree", return_value=(92, sample_hits())
        ):
            result = observe_window(self.backend, guard, PATH, 100, bridge, Mock())
        self.assertEqual(result, Observation.CONFLICT)


if __name__ == "__main__":
    unittest.main()
