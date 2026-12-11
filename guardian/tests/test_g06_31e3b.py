"""G06-31E3B: повний модельний TWS recovery, без native I/O."""

import io
import os
import sys
import tempfile
import unittest
from pathlib import Path
from typing import cast
from unittest.mock import Mock, patch

from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.guardian_credentials import CredentialStore
from guardian.process_identity import NativeIdentity
from guardian.process_monitor import ProcessBackend, ProcessIdentity
from guardian.recovery_cycle import RecoveryCycle
from guardian.tests.test_g06_30b10 import FakeJAB, node
from guardian.tws_active_recovery import (
    ActiveTwsRecoveryAdapter,
    PendingReader,
    make_frame,
    receive_frame,
    submit_form,
)

MODULE = "guardian.tws_active_recovery"
PATH = r"C:\Jts\tws.exe"
GATEWAY = r"C:\Jts\ibgateway\1050\ibgateway.exe"
LGE = r"D:\LGE\LGE.exe"
PROFILE = "TWS"


class LoginJAB(FakeJAB):
    """Лише синтетичний UI; жодних викликів DLL."""

    def __init__(self, *, click_ok=True):
        super().__init__(click_ok=click_ok)
        self.paper = node("toggle button", "Paper Trading", action=True)
        self.live = node("toggle button", "Live Trading", action=True)
        self.login = node("push button", "Paper Log In", action=True)
        self.user = node("text", "")
        self.password = node("password text", "")
        self.base = "showing,visible,enabled,focusable"
        self.paper.states_en_US = (self.base + ",checked").encode("utf-16-le")
        self.live.states_en_US = self.base.encode("utf-16-le")
        for field in (self.user, self.password):
            field.states_en_US = (self.base + ",editable").encode("utf-16-le")
        self.main = node(
            "frame",
            "",
            (
                self.paper,
                self.live,
                self.login,
                self.user,
                self.password,
            ),
        )
        self.filled = set()
        self.update_button()

    def update_button(self):
        states = self.base if len(self.filled) == 2 else "showing,visible,focusable"
        self.login.states_en_US = states.encode("utf-16-le")

    @staticmethod
    def pump():
        pass

    def _set_text(self, _vm, ref, buf):
        field = "user" if ref is self.user else "password"
        if buf[0] == "\0":
            self.filled.discard(field)
        else:
            self.filled.add(field)
        self.update_button()
        return True

    def click(self, _vm, ref):
        if ref is not self.login:
            raise AssertionError("UNEXPECTED_ACTION")
        self.clicks.append("Paper Log In")
        return self.click_ok


class IntegratedRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        directory = Path(tmp.name)
        self.fence = AuthFence(directory)
        self.fence.provision()
        self.fence.__enter__()
        self.addCleanup(self.fence.__exit__, None, None, None)
        path_patch = patch(f"{MODULE}.fence_path", return_value=self.fence.path)
        path_patch.start()
        self.addCleanup(path_patch.stop)
        self.store = CredentialStore()
        self.addCleanup(self.store.close)
        self.store.put(PROFILE, bytearray(b"fixture-user"), bytearray(b"fixture-pass"))
        self.owner = NativeIdentity(os.getpid(), sys.executable, 2, 11, b"sid")
        self.target = NativeIdentity(42, PATH, 2, 12, b"sid")
        self.api = Mock()
        self.api.read.side_effect = self.read_identity
        self.backend = Mock(session_id=2, children=[])
        self.backend.snapshot.return_value = []
        self.backend.start.side_effect = self.start_process
        self.bridge = LoginJAB()
        self.exchange = Mock(side_effect=self.exchange_model)
        self.adapter = ActiveTwsRecoveryAdapter(
            self.backend,
            PATH,
            self.fence,
            gateway=GATEWAY,
            lge=LGE,
            api=self.api,
            exchange=self.exchange,
            allow_submit=True,
        )
        self.adapter.runner = Mock(return_value=Observation.LOGIN)
        profile = Profile(
            PROFILE,
            PATH,
            enabled=True,
            auto_start=True,
            initial_intent=Intent.RUN,
            missing_grace=1,
        )
        profiles = {PROFILE: profile}
        intents = IntentStore(directory / "intent.json", profiles)
        self.now = 0
        self.core = Guardian(
            profiles,
            intents,
            cast(ProcessBackend, self.backend),
            2,
            lambda *_a, **_kw: None,
            lambda: self.now,
        )
        self.cycle = RecoveryCycle(
            self.core, self.adapter, self.store, fence=self.fence, profile=PROFILE
        )

    def read_identity(self, pid):
        return self.owner if pid == self.owner.pid else self.target

    def start_process(self, _path):
        self.backend.snapshot.return_value = [ProcessIdentity(42, PATH, 2)]
        child = Mock(pid=42, args=[PATH])
        child.poll.return_value = None
        self.backend.children = [child]

    def exchange_model(self, frame, command_factory, _deadline):
        self.assertTrue(self.fence.pending())
        command = command_factory(123)
        self.assertNotIn("fixture-user", str(command))
        self.assertNotIn("fixture-pass", str(command))
        with CredentialStore() as received:
            receive_frame(io.BytesIO(frame), received)
            reader = PendingReader()
            reader.accept_dispatch()
            submit_form(self.bridge, 1, self.bridge.verify, reader, received)
            self.assertFalse(received.has_credentials(PROFILE))
        return 0

    def tick(self, now):
        self.now = now
        return self.cycle.tick(authorize_submission=True)

    def launch(self):
        self.assertEqual(self.tick(0).process, State.MISSING_GRACE)
        self.assertEqual(self.tick(1).process, State.STARTING)

    def test_cycle_dispatch_once_and_ready_resolves(self):
        self.launch()
        self.assertTrue(self.tick(2).submitted)
        self.assertTrue(self.fence.pending())
        self.assertEqual(self.bridge.clicks, ["Paper Log In"])
        self.assertEqual(self.bridge.outstanding, 0)
        self.assertTrue(self.store.has_credentials(PROFILE))
        self.adapter.runner.return_value = Observation.CONNECTED
        self.assertEqual(self.tick(3).auth, AuthState.READY)
        self.assertFalse(self.fence.pending())
        self.assertEqual(self.tick(4).auth, AuthState.READY)
        self.exchange.assert_called_once()
        self.assertFalse(any(self.exchange.call_args.args[0]))

    def test_uncertain_submit_stays_pending_no_retry(self):
        self.bridge.click_ok = False
        self.launch()
        self.assertEqual(self.tick(2).auth, AuthState.OPERATOR_REQUIRED)
        self.assertTrue(self.fence.pending())
        self.assertEqual(self.tick(3).auth, AuthState.OPERATOR_REQUIRED)
        self.exchange.assert_called_once()
        self.assertEqual(self.bridge.clicks, ["Paper Log In"])
        self.assertEqual(self.bridge.outstanding, 0)

    def test_inherited_pending_cannot_dispatch(self):
        self.start_process(PATH)
        self.fence.arm()
        self.fence.__exit__(None, None, None)
        self.fence.__enter__()
        with self.assertRaisesRegex(RuntimeError, "FENCE_SUBMISSION_NOT_OWNED"):
            self.adapter.submit(self.adapter.bind(42), self.store)
        self.exchange.assert_not_called()
        self.assertTrue(self.fence.pending())

    def test_claim_prevents_second_dispatch(self):
        self.start_process(PATH)
        guard = self.adapter.bind(42)
        self.fence.arm()
        self.exchange.side_effect = None
        self.exchange.return_value = 2
        self.assertFalse(self.adapter.submit(guard, self.store))
        with self.assertRaisesRegex(RuntimeError, "FENCE_SUBMISSION_NOT_OWNED"):
            self.adapter.submit(guard, self.store)
        self.exchange.assert_called_once()
        self.assertTrue(self.fence.pending())

    def test_activation_and_fence_path_required(self):
        self.start_process(PATH)
        guard = self.adapter.bind(42)
        self.fence.arm()
        self.adapter.allow_submit = False
        with self.assertRaisesRegex(RuntimeError, "NATIVE_SUBMISSION_NOT_ENABLED"):
            self.adapter.submit(guard, self.store)
        self.adapter.allow_submit = True
        with patch(f"{MODULE}.fence_path", return_value=self.fence.path.parent):
            with self.assertRaisesRegex(RuntimeError, "TWS_FENCE_PATH_MISMATCH"):
                self.adapter.submit(guard, self.store)
        self.exchange.assert_not_called()
        self.assertTrue(self.fence.pending())

    def test_external_process_never_submitted(self):
        self.backend.snapshot.return_value = [ProcessIdentity(42, PATH, 2)]
        self.assertEqual(self.tick(0).auth, AuthState.WAIT_LOGIN)
        self.exchange.assert_not_called()
        self.assertFalse(self.fence.pending())

    def test_worker_claim_requires_received_dispatch(self):
        self.fence.arm()
        reader = PendingReader()
        with self.assertRaisesRegex(RuntimeError, "WORKER_DISPATCH_BLOCKED"):
            reader.claim_submission()
        reader.accept_dispatch()
        reader.claim_submission()
        with self.assertRaisesRegex(RuntimeError, "WORKER_DISPATCH_BLOCKED"):
            reader.claim_submission()
        self.assertTrue(self.fence.pending())

    def test_frame_rejects_trailing_data(self):
        frame = make_frame(self.store)
        frame.append(1)
        with CredentialStore() as received:
            with self.assertRaisesRegex(RuntimeError, "IPC_PAYLOAD_INVALID"):
                receive_frame(io.BytesIO(frame), received)
            self.assertFalse(received.has_credentials(PROFILE))

    def test_wrong_mode_no_submit(self):
        self.bridge.paper.states_en_US = self.bridge.base.encode("utf-16-le")
        self.bridge.live.states_en_US = (self.bridge.base + ",checked").encode(
            "utf-16-le"
        )
        self.launch()
        self.assertEqual(self.tick(2).auth, AuthState.OPERATOR_REQUIRED)
        self.assertTrue(self.fence.pending())
        self.assertFalse(self.bridge.clicks)
        self.assertFalse(self.bridge.filled)
        self.assertEqual(self.bridge.outstanding, 0)


if __name__ == "__main__":
    unittest.main()
