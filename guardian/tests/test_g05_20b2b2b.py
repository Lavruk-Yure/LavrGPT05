"""Активний виконавець: лише синтетичні дані та модельний Gateway."""

import io
import ctypes
from contextlib import redirect_stdout
import os
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from guardian.active_auth_executor import (
    MAGIC, PipeWriter, active_command, authorized_once, exchange_active,
    make_active_frame, receive_active, remaining_ms, require_pending, run_action,
)
from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthMachine, Observation
from guardian.guardian_credentials import CredentialStore
from guardian.worker_ipc import HEADER, PROFILE, make_frame, worker_command
from guardian.worker_job import BOOL, dummy_command
from guardian.tests.test_g05_15 import FakePaper
from guardian.tests.test_g05_13 import REFS


def fill(store):
    store.put(PROFILE, bytearray(b"example-user"), bytearray(b"example-pass"))


class FrameTests(unittest.TestCase):
    def test_roundtrip(self):
        with CredentialStore() as sender, CredentialStore() as receiver:
            fill(sender)
            frame = make_active_frame(sender)
            receive_active(io.BytesIO(frame), receiver)
            with receiver.borrow(PROFILE) as (user, password):
                self.assertEqual(user, b"example-user")
                self.assertEqual(password, b"example-pass")

    def test_rejects_bad_frames(self):
        cases = [HEADER.pack(b"LGE1", 1, 1) + b"ab",
                 HEADER.pack(MAGIC, 0, 1) + b"b",
                 HEADER.pack(MAGIC, 129, 1),
                 HEADER.pack(MAGIC, 1, 1) + b"a",
                 HEADER.pack(MAGIC, 1, 1) + b"abc",
                 HEADER.pack(MAGIC, 1, 1) + b"\0b"]
        for frame in cases:
            with CredentialStore() as receiver:
                with self.assertRaises(ValueError):
                    receive_active(io.BytesIO(frame), receiver)
                self.assertFalse(receiver.has_credentials(PROFILE))

    def test_oversized_field(self):
        with CredentialStore() as store:
            store.put(PROFILE, bytearray(b"a" * 129), bytearray(b"b"))
            with self.assertRaisesRegex(ValueError, "IPC_FIELD_SIZE"):
                make_active_frame(store)

    def test_command_has_no_credentials(self):
        guard = SimpleNamespace(target=SimpleNamespace(pid=2, created=20),
                                owner_pid=1, owner=SimpleNamespace(created=10))
        command = active_command(123, guard, "gateway.exe", "lge.exe", "fence")
        self.assertIn("--worker", command)
        self.assertIn("123", command)
        self.assertNotIn("example-user", " ".join(command))
        self.assertNotIn("example-pass", " ".join(command))

    def test_elapsed_deadline(self):
        with self.assertRaisesRegex(RuntimeError, "AUTH_TIMEOUT"):
            remaining_ms(time.monotonic() - 1)

    def test_writer_wipes(self):
        read_fd, write_fd = os.pipe()
        frame = bytearray(b"synthetic")
        try:
            writer = PipeWriter(write_fd, frame)
            writer.thread.start()
            writer.wait(time.monotonic() + 5)
            self.assertEqual(os.read(read_fd, 20), b"synthetic")
            self.assertEqual(frame, bytearray(9))
        finally:
            os.close(read_fd)

    def test_writer_broken_pipe_wipes(self):
        read_fd, write_fd = os.pipe()
        os.close(read_fd)
        frame = bytearray(b"synthetic")
        writer = PipeWriter(write_fd, frame)
        writer.thread.start()
        with self.assertRaisesRegex(RuntimeError, "IPC_WRITE_FAILED_OR_TIMEOUT"):
            writer.wait(time.monotonic() + 5)
        self.assertEqual(frame, bytearray(9))


class FenceExecutorTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.fence = AuthFence(Path(self.temp.name))
        self.fence.provision()
        self.store = CredentialStore()
        self.addCleanup(self.store.close)
        fill(self.store)
        self.verify = Mock()
        self.confirm = Mock(return_value=True)
        self.machine = AuthMachine()
        self.exchange = Mock(return_value=0)

    def execute(self):
        return authorized_once(self.fence, self.machine, self.store,
                               self.verify, self.exchange, self.confirm)

    def test_arm_precedes_exchange_and_ready_clears(self):
        with self.fence:
            def exchange(_deadline):
                self.assertTrue(self.fence.pending())
                return 0

            self.exchange.side_effect = exchange
            self.execute()
            self.assertFalse(self.fence.pending())
            self.exchange.assert_called_once()

    def test_inherited_pending_blocks(self):
        with self.fence:
            self.fence.arm()
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, "FENCE_OPERATOR_REQUIRED"):
                self.execute()
            self.exchange.assert_not_called()

    def test_nonzero_worker_latches(self):
        with self.fence:
            self.exchange.return_value = 2
            with self.assertRaisesRegex(RuntimeError, "AUTH_OUTCOME_UNKNOWN"):
                self.execute()
            self.assertTrue(self.fence.pending())
            self.exchange.assert_called_once()

    def test_timeout_latches(self):
        with self.fence:
            self.exchange.side_effect = RuntimeError("AUTH_TIMEOUT")
            with self.assertRaisesRegex(RuntimeError, "AUTH_TIMEOUT"):
                self.execute()
            self.assertTrue(self.fence.pending())

    def test_failed_ready_check_latches(self):
        with self.fence:
            self.confirm.return_value = False
            with self.assertRaisesRegex(RuntimeError, "READY_NOT_CONFIRMED"):
                self.execute()
            self.assertTrue(self.fence.pending())

    def test_changed_identity_latches(self):
        with self.fence:
            self.verify.side_effect = [None, None, RuntimeError("TARGET_CHANGED")]
            with self.assertRaisesRegex(RuntimeError, "TARGET_CHANGED"):
                self.execute()
            self.assertTrue(self.fence.pending())

    def test_arm_failure_prevents_worker(self):
        with self.fence:
            with patch.object(self.fence, "arm", side_effect=OSError):
                with self.assertRaises(OSError):
                    self.execute()
            self.exchange.assert_not_called()

    def test_worker_reads_only_pending(self):
        with patch("guardian.active_auth_executor.fence_directory",
                   return_value=Path(self.temp.name)):
            with self.fence:
                with self.assertRaisesRegex(RuntimeError, "FENCE_PENDING_REQUIRED"):
                    require_pending(self.fence.path)
                self.fence.arm()
                require_pending(self.fence.path)


class ActionTests(unittest.TestCase):
    def setUp(self):
        self.bridge = FakePaper()
        identity = SimpleNamespace(pid=42, sid=b"sid", session_id=1, created=2)
        owner = SimpleNamespace(sid=b"sid", session_id=1, created=1)
        guard = SimpleNamespace(owner=owner, target=identity)
        self.args = SimpleNamespace(gateway="gateway.exe", lge="lge.exe",
                                    pid=42, created=2, owner=7,
                                    owner_created=1, fence="fence")
        self.bridge.root = Mock(return_value=(1, 1))
        api = Mock()
        api.read.return_value = identity
        job = Mock()

        def in_job(_process, _job, member):
            ctypes.cast(member, ctypes.POINTER(BOOL)).contents.value = 1
            return True

        job.in_job.side_effect = in_job
        self.ports = Mock(side_effect=lambda *_args: (
            "NOT_LISTENING", "LISTENING_OWNED" if self.bridge.clicks
            else "NOT_LISTENING"
        ))
        self.pending = Mock()
        self.observer = Mock(return_value=Observation.CONNECTED)

        def discover_form(_api, _vm, _root, *, on_controls):
            on_controls({}, REFS)

        replacements = dict(
            WindowsIdentityAPI=Mock(return_value=api),
            WindowsBackend=Mock(), IdentityGuard=Mock(return_value=guard),
            JobAPI=Mock(return_value=job),
            check_isolation=Mock(return_value=identity),
            require_pending=self.pending, login_window=Mock(return_value=99),
            target_windows=Mock(return_value=(99,)), port_snapshot=self.ports,
            PaperJAB=Mock(return_value=self.bridge), discover=discover_form,
            observe_window=self.observer,
        )
        patcher = patch.multiple("guardian.active_auth_executor", **replacements)
        patcher.start()
        self.addCleanup(patcher.stop)

    def execute(self, *, truncated=False):
        with CredentialStore() as sender, CredentialStore() as receiver:
            fill(sender)
            frame = make_active_frame(sender)
            if truncated:
                frame.pop()
            with redirect_stdout(io.StringIO()):
                run_action(self.args, io.BytesIO(frame), receiver)
            self.assertFalse(receiver.has_credentials(PROFILE))

    def test_single_click_and_ready(self):
        self.execute()
        self.assertEqual(self.bridge.clicks, 1)
        self.observer.assert_called_once()

    def test_live_rejected_before_write(self):
        self.bridge.paper = False
        with self.assertRaisesRegex(RuntimeError, "PAPER_MODE_REQUIRED"):
            self.execute()
        self.assertEqual(self.bridge.clicks, 0)
        self.assertFalse(self.bridge.writes)

    def test_truncated_before_write(self):
        with self.assertRaisesRegex(ValueError, "IPC_TRUNCATED"):
            self.execute(truncated=True)
        self.assertEqual(self.bridge.clicks, 0)
        self.assertFalse(self.bridge.writes)

    def test_fence_required_before_write(self):
        self.pending.side_effect = RuntimeError("FENCE_PENDING_REQUIRED")
        with self.assertRaisesRegex(RuntimeError, "FENCE_PENDING_REQUIRED"):
            self.execute()
        self.assertEqual(self.bridge.clicks, 0)
        self.assertFalse(self.bridge.writes)

    def test_uncertain_click_is_not_repeated(self):
        self.bridge.click_ok = False
        with self.assertRaisesRegex(RuntimeError, "CLICK_OUTCOME_UNKNOWN"):
            self.execute()
        self.assertEqual(self.bridge.clicks, 1)
        self.observer.assert_not_called()


@unittest.skipUnless(os.name == "nt", "Native Windows")
class NativeTransportTests(unittest.TestCase):
    def test_existing_synthetic_worker(self):
        with CredentialStore() as store:
            store.put(PROFILE, bytearray(b"guardian-ipc-test"),
                      bytearray(b"synthetic-only-42"))
            frame = make_frame(store)
            self.assertEqual(exchange_active(frame, worker_command,
                                             time.monotonic() + 10), 0)
            self.assertEqual(frame, bytearray(len(frame)))

    def test_timeout_closes_dummy_job(self):
        frame = bytearray(b"dummy")
        with self.assertRaisesRegex(RuntimeError, "AUTH_WORKER_TIMEOUT"):
            exchange_active(frame, lambda _handle: dummy_command(30),
                            time.monotonic() + 2)
        self.assertEqual(frame, bytearray(len(frame)))


if __name__ == "__main__":
    unittest.main()
