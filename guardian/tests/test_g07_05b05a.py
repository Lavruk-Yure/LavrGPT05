"""G07-05B-05A TEST_ONLY: перевірка wiring, без нативних I/O."""

import io
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from guardian import paper_gui_acceptance as acceptance
from guardian.auth_fence import AuthFence
from guardian.auth_state_machine import AuthState, Observation
from guardian.guardian_core import State
from guardian.guardian_credentials import CredentialStore
from guardian.process_monitor import ProcessIdentity
from guardian.recovery_native_session import GATEWAY, TWS
from guardian.recovery_permission import RecoveryPermission
from guardian.tests.test_g07_05b03d3 import CoexistenceIO


def setup_paths(root):
    paths = {
        GATEWAY: str(root / "gateway/ibgateway.exe"),
        TWS: str(root / "tws/tws.exe"),
        "LGE": str(root / "LGE.exe"),
    }
    for name, path in paths.items():
        exe = Path(path)
        exe.parent.mkdir(parents=True, exist_ok=True)
        exe.touch()
        if name != "LGE":
            dll = exe.parent / "jre/bin/windowsaccessbridge-64.dll"
            dll.parent.mkdir(parents=True)
            dll.touch()
    return paths


class PaperGuiAcceptanceTests(unittest.TestCase):
    def test_native_factory_wiring(self):
        for name in (GATEWAY, TWS):
            with self.subTest(profile=name), tempfile.TemporaryDirectory() as tmp:
                with patch.dict(os.environ, {"LOCALAPPDATA": tmp}):
                    self.check_factory(name, Path(tmp))

    def test_ready_process_exits_during_passive_observation(self):
        for name in (GATEWAY, TWS):
            for fault in (
                "exit_worker",
                "exit_identity",
                "live_failure",
                "replacement",
                "pending_exit",
                "exit_access_denied",
                "live_access_denied",
                "late_exit_access_denied",
                "replacement_access_denied",
                "unknown_access_denied",
            ):
                with self.subTest(profile=name, fault=fault):
                    with (
                        tempfile.TemporaryDirectory() as tmp,
                        patch.dict(
                            os.environ,
                            {"LOCALAPPDATA": tmp},
                        ),
                    ):
                        self.check_factory(name, Path(tmp), fault=fault)

    def check_factory(self, name, root, *, fault=None):
        paths = setup_paths(root)
        directory = acceptance.fence_directory(name)
        directory.mkdir(parents=True)
        AuthFence(directory).provision()
        model = CoexistenceIO(name, paths)
        permission = RecoveryPermission()
        lease = permission.enable()
        if lease is None:
            raise AssertionError("LEASE_REQUIRED")
        factory = acceptance.make_factory(name)
        output = io.StringIO()

        def exchange(frame, command, deadline):
            worker_result = model.exchange(frame, command, deadline)
            model.observation = Observation.CONNECTED
            return worker_result

        def observe(command):
            if (
                model.now == 20
                and fault
                in (
                    "exit_worker",
                    "live_failure",
                    "replacement",
                )
            ) or (model.now == 5 and fault == "pending_exit"):
                if fault != "live_failure":
                    target = model.target
                    if target is None:
                        raise AssertionError("TARGET_REQUIRED")
                    model.lose()
                    if fault == "replacement":
                        model.inventory.items.append(
                            ProcessIdentity(
                                target.pid,
                                target.executable,
                                target.session_id,
                            )
                        )
                raise RuntimeError("JAB_WORKER_FAILED")
            return model.observe(command)

        original_read = model.read
        original_inventory = model.inventory.inventory
        inventory_reads = 0

        def inventory(names):
            nonlocal inventory_reads
            if model.now == 20 and fault in {
                "exit_access_denied",
                "live_access_denied",
                "late_exit_access_denied",
                "replacement_access_denied",
                "unknown_access_denied",
            }:
                inventory_reads += 1
                # core.tick бачить процес; наступний snapshot потрапляє в race.
                if inventory_reads == 2:
                    target = model.target
                    if target is None:
                        raise AssertionError("TARGET_REQUIRED")
                    if fault not in ("live_access_denied", "late_exit_access_denied"):
                        model.lose()
                    if fault == "replacement_access_denied":
                        model.inventory.items.append(
                            ProcessIdentity(
                                target.pid,
                                target.executable,
                                target.session_id,
                            )
                        )
                    error = PermissionError(13, "fixture access denied")
                    winerror = 32 if fault == "unknown_access_denied" else 5
                    setattr(error, "winerror", winerror)
                    raise error
            return original_inventory(names)

        def wait_child(timeout):
            self.assertEqual(timeout, 1.0)
            if fault == "late_exit_access_denied":
                model.lose()
                return 0
            raise subprocess.TimeoutExpired("fixture", timeout)

        def read(pid):
            if (
                fault == "exit_identity"
                and model.now == 20
                and model.target is not None
                and pid == model.target.pid
            ):
                model.lose()
                raise OSError("PROCESS_NOT_ALIVE")
            return original_read(pid)

        blocked = fault in (
            "live_failure",
            "replacement",
            "pending_exit",
            "live_access_denied",
            "replacement_access_denied",
            "unknown_access_denied",
        )
        exits = fault in (
            "exit_worker",
            "exit_identity",
            "exit_access_denied",
            "late_exit_access_denied",
        )

        with (
            patch.object(model, "read", read),
            patch.object(model.inventory, "inventory", inventory),
            patch.object(acceptance, "WindowsAPI", return_value=model.inventory),
            patch.object(acceptance, "WindowsIdentityAPI", return_value=model),
            patch.object(acceptance, "current_session_id", return_value=2),
            patch.object(acceptance.subprocess, "Popen", side_effect=model.launch),
            patch.object(acceptance.gateway_auth, "exchange_active", exchange),
            patch.object(acceptance, "run_worker", observe),
            patch.object(acceptance, "gateway_login_ready", model.login_ready),
            patch.object(acceptance, "is_login_window", model.login_ready),
            patch.object(acceptance, "monotonic", lambda: model.now),
            redirect_stdout(output),
            CredentialStore() as store,
        ):
            acceptance.preflight(name, paths)
            store.put(name, bytearray(b"fixture-user"), bytearray(b"fixture-pass"))
            other = TWS if name == GATEWAY else GATEWAY
            with self.assertRaisesRegex(ValueError, "PAPER_TEST_PROFILE_MISMATCH"):
                factory(other, paths, store, permission, lease)
            with factory(name, paths, store, permission, lease) as tick:

                def step(now):
                    model.now = now
                    return tick()

                self.assertEqual(step(0).process, State.MISSING_GRACE)
                self.assertEqual(step(3).process, State.STARTING)
                self.assertTrue(step(4).submitted)
                if fault == "pending_exit":
                    self.assertEqual(step(5).auth, AuthState.OPERATOR_REQUIRED)
                else:
                    self.assertEqual(step(5).auth, AuthState.READY)
                    model.add_lge()
                    self.assertEqual(step(6).auth, AuthState.READY)
                    if model.child is None:
                        raise AssertionError("CHILD_REQUIRED")
                    with patch.object(
                        model.child, "wait", create=True, side_effect=wait_child
                    ):
                        if exits or blocked:
                            result = step(20)
                        else:
                            result = None
                    if exits:
                        if result is None:
                            raise AssertionError("RESULT_REQUIRED")
                        self.assertEqual(result.auth, AuthState.STARTING)
                        self.assertEqual((model.launches, model.submissions), (1, 1))
                        self.assertEqual(step(21).process, State.MISSING_GRACE)
                        start = 24
                    elif blocked:
                        if result is None:
                            raise AssertionError("RESULT_REQUIRED")
                        self.assertEqual(result.auth, AuthState.OPERATOR_REQUIRED)
                        start = None
                    else:
                        model.lose()
                        self.assertEqual(step(20).process, State.MISSING_GRACE)
                        start = 23
                    if start is not None:
                        self.assertEqual(step(start).process, State.STARTING)
                        self.assertTrue(step(start + 1).submitted)
                        self.assertEqual(step(start + 2).auth, AuthState.READY)
                if blocked:
                    self.assertEqual(step(50).auth, AuthState.OPERATOR_REQUIRED)
            count = 1 if blocked else 2
            self.assertEqual((model.launches, model.submissions), (count, count))
            self.assertTrue(all(not any(frame) for frame in model.frames))
            with AuthFence(directory) as reopened:
                self.assertEqual(reopened.pending(), fault == "pending_exit")
        text = output.getvalue()
        if fault != "pending_exit":
            self.assertIn("STATE=READY; FENCE_PENDING=False", text)
        self.assertIn(f"AUTH_DISPATCHES={count}; SUBMITS_REPORTED={count}", text)
        self.assertEqual("READY_EXIT_CONFIRMED" in text, exits)
        if fault in (
            "exit_access_denied",
            "late_exit_access_denied",
            "live_access_denied",
            "replacement_access_denied",
        ):
            self.assertIn("CODE=WIN32_ACCESS_DENIED; WINERROR=5", text)
        reasons = {
            "live_access_denied": "CHILD_STILL_RUNNING",
            "replacement_access_denied": "EXIT_PROOF_FAILED",
            "unknown_access_denied": "UNCLASSIFIED_ERROR",
        }
        if fault in reasons:
            self.assertIn(f"REASON={reasons[fault]}", text)
        self.assertNotIn("fixture-user", text)
        self.assertNotIn("fixture-pass", text)
        self.assertFalse((directory / "intent.json").exists())

    def test_preflight_does_not_create_or_clear_fence(self):
        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.dict(
                os.environ,
                {"LOCALAPPDATA": tmp},
            ),
        ):
            paths = setup_paths(Path(tmp))
            directory = acceptance.fence_directory(GATEWAY)
            with self.assertRaisesRegex(RuntimeError, "FENCE_UNAVAILABLE"):
                acceptance.preflight(GATEWAY, paths)
            self.assertFalse(directory.exists())
            directory.mkdir(parents=True)
            AuthFence(directory).provision()
            with AuthFence(directory) as fence:
                fence.arm()
            with self.assertRaisesRegex(RuntimeError, "INHERITED_PENDING"):
                acceptance.preflight(GATEWAY, paths)
            with AuthFence(directory) as fence:
                self.assertTrue(fence.pending())


if __name__ == "__main__":
    unittest.main()
