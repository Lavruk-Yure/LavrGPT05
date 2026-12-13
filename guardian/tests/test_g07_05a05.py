"""G07-05A-05: модель групи та одноразового LGE Submit, без Windows UI."""

import io
import tempfile
import unittest
from contextlib import redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from guardian.auth_fence import AuthFence
from guardian.guardian_credentials import LgePasswordStore
from guardian.LGE_Guardian import observe
from guardian.lge_native_auth import Form, LgeUIA, authorize_once
from guardian.lge_process_group import LgeGroupGuard
from guardian.process_identity import NativeIdentity
from guardian.process_monitor import ProcessIdentity

PATH = r"D:\LGE\LGE.exe"
GATEWAY = r"C:\Jts\ibgateway.exe"


class GroupTests(unittest.TestCase):
    def setUp(self):
        self.backend = Mock(session_id=2)
        self.backend.snapshot.return_value = [
            ProcessIdentity(10, PATH, 2),
            ProcessIdentity(11, PATH, 2),
        ]
        self.links = {10: 8, 11: 10}
        self.identities = {
            1: NativeIdentity(1, r"C:\Guardian.exe", 2, 50, b"user"),
            10: NativeIdentity(10, PATH, 2, 100, b"user"),
            11: NativeIdentity(11, PATH, 2, 200, b"user"),
        }
        self.api = Mock()
        self.api.read.side_effect = self.identities.__getitem__

    def bind(self, isolated=False):
        return LgeGroupGuard(
            self.backend,
            PATH,
            api=self.api,
            owner_pid=1,
            parent_reader=lambda: self.links,
            isolated=isolated,
        )

    def test_group_and_observe(self):
        group = self.bind()
        self.assertEqual(group.verify().pid, 11)
        self.assertEqual(group.window(lambda _: ((11, 123),)), 123)
        with patch("guardian.lge_process_group.LgeGroupGuard", return_value=group):
            self.assertEqual(
                observe(self.backend, {"LGE": PATH}, 4002),
                [("LGE", "PRESENT", 11, None)],
            )
        with self.assertRaises(RuntimeError):
            group.window(lambda _: ((10, 122), (11, 123)))

    def test_group_conflict(self):
        with patch(
            "guardian.lge_process_group.LgeGroupGuard",
            side_effect=RuntimeError("LGE_GROUP_INVALID"),
        ):
            self.assertEqual(
                observe(self.backend, {"LGE": PATH}, 4002),
                [("LGE", "CONFLICT", None, None)],
            )
        self.links[11] = 8
        with self.assertRaisesRegex(RuntimeError, "LGE_PARENT_LINK_INVALID"):
            self.bind()
        self.links[11] = 10
        self.backend.snapshot.return_value.append(ProcessIdentity(12, GATEWAY, 2))
        with self.assertRaisesRegex(RuntimeError, "ISOLATION_REQUIRED"):
            self.bind(isolated=True)
        self.assertEqual(self.bind().verify().pid, 11)

    def test_reused_pid_and_foreign_sid(self):
        group = self.bind()
        self.identities[11] = replace(self.identities[11], created=201)
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            group.verify()
        self.identities[11] = replace(self.identities[11], sid=b"other")
        with self.assertRaisesRegex(RuntimeError, "FOREIGN_USER"):
            self.bind()


class SubmitTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.fence = AuthFence(Path(temp.name))
        self.fence.provision()
        self.store = LgePasswordStore()
        self.store.put(bytearray(b"fixture"))
        self.addCleanup(self.store.close)
        self.guard = Mock()
        self.ui = Mock()
        self.form = Form(100, (1,), (2,), (3,))
        self.ui.signature.return_value = self.form
        self.ui.authenticated_window.return_value = 101, (4,)
        self.now = 0.0

    def pause(self, seconds):
        self.now += seconds

    def authorize(self, permitted: object = True):
        authorize_once(
            self.ui,
            self.guard,
            self.store,
            self.fence,
            permitted=permitted,
            clock=lambda: self.now,
            pause=self.pause,
        )

    def test_success_one_submit(self):
        with self.fence:
            self.authorize()
            self.assertFalse(self.fence.pending())
            self.ui.set_password.assert_called_once()
            self.ui.submit.assert_called_once_with(self.form, self.fence)
            self.ui.clear_password.assert_not_called()

    def test_transient_root_on_both_observations(self):
        main = 101, (4,)
        self.ui.authenticated_window.side_effect = [
            RuntimeError("UIA_ROOT_NOT_READY"),
            main,
            RuntimeError("UIA_ROOT_NOT_READY"),
            main,
            main,
        ]
        with self.fence:
            self.authorize()
            self.assertFalse(self.fence.pending())
        self.ui.submit.assert_called_once()
        self.ui.set_password.assert_called_once()
        self.assertEqual(self.ui.authenticated_window.call_count, 5)

    def test_persistent_transient_root_keeps_pending(self):
        self.ui.authenticated_window.side_effect = RuntimeError("UIA_ROOT_NOT_READY")
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, "LGE_AUTH_OUTCOME_UNKNOWN"):
                self.authorize()
            self.assertTrue(self.fence.pending())
        self.ui.submit.assert_called_once()
        self.ui.clear_password.assert_not_called()

    def test_foreign_root_blocks_without_retry(self):
        self.ui.authenticated_window.side_effect = RuntimeError("UIA_ROOT_INVALID")
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, "UIA_ROOT_INVALID"):
                self.authorize()
            self.assertTrue(self.fence.pending())
        self.ui.authenticated_window.assert_called_once()
        self.ui.submit.assert_called_once()

    def test_changed_form_clears_and_preserves_pending(self):
        changed = self.form._replace(button_id=(5,))
        self.ui.signature.side_effect = [self.form, self.form, changed]
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, "LGE_FORM_CHANGED"):
                self.authorize()
            self.assertTrue(self.fence.pending())
            self.ui.clear_password.assert_called_once()
            self.ui.submit.assert_not_called()
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, "LGE_AUTH_NOT_PERMITTED"):
                self.authorize()
        self.ui.set_password.assert_called_once()

    def test_no_permission_or_uncertain_submit(self):
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, "LGE_AUTH_NOT_PERMITTED"):
                self.authorize(permitted=1)
            self.assertFalse(self.fence.pending())
            self.ui.set_password.assert_not_called()
            self.ui.authenticated_window.return_value = None
            with self.assertRaisesRegex(RuntimeError, "LGE_AUTH_OUTCOME_UNKNOWN"):
                self.authorize()
            self.assertTrue(self.fence.pending())
            self.ui.submit.assert_called_once()
            self.ui.clear_password.assert_not_called()
        with self.fence:
            self.assertTrue(self.fence.pending())
            with self.assertRaisesRegex(RuntimeError, "LGE_AUTH_NOT_PERMITTED"):
                self.authorize()
        self.ui.submit.assert_called_once()


class RootTests(unittest.TestCase):
    def test_root_classification(self):
        ui = object.__new__(LgeUIA)
        ui.guard = Mock()
        ui.guard.child.target.pid = 11
        ui.guard.window.return_value = 100
        ui.types = Mock(UIA_WindowControlTypeId=50032)
        ui.uia = Mock()
        root = Mock(
            CurrentProcessId=11, CurrentControlType=50032, CurrentIsOffscreen=False
        )
        ui.uia.ElementFromHandle.return_value = root
        self.assertEqual(ui.root(), (100, root))
        root.CurrentIsOffscreen = True
        with self.assertRaisesRegex(RuntimeError, "UIA_ROOT_NOT_READY"):
            ui.root()
        root.CurrentProcessId = 12
        root.CurrentClassName = "MainAppWindow"
        root.CurrentAutomationId = "QApplication.MainAppWindow"
        root.CurrentNativeWindowHandle = 100
        with patch("guardian.lge_native_auth.window_owner_pid", return_value=11):
            with redirect_stdout(io.StringIO()) as output:
                with self.assertRaisesRegex(RuntimeError, "UIA_ROOT_INVALID"):
                    ui.root()
            report = output.getvalue()
            self.assertIn("HWND=100; EXPECTED_GUI_PID=11; UIA_ROOT_PID=12", report)
            self.assertIn("HWND_OWNER_PID=11", report)
            self.assertIn("UIA_NATIVE_HWND=100", report)
            self.assertIn("UIA_ROOT_CLASS='MainAppWindow'", report)
            self.assertIn("UIA_ROOT_AUTOMATION_ID='QApplication.MainAppWindow'", report)
            root.CurrentProcessId = 11
            root.CurrentIsOffscreen = False
            with redirect_stdout(io.StringIO()) as output:
                self.assertEqual(ui.root(diagnostic=True), (100, root))
            self.assertIn("UIA_ROOT_PID=11", output.getvalue())
        ui.uia.ElementFromHandle.return_value = None
        with self.assertRaisesRegex(RuntimeError, "UIA_ROOT_NOT_READY"):
            ui.root()

    def test_disappearing_hwnd_requires_both_zero_pids(self):
        ui = object.__new__(LgeUIA)
        ui.guard = Mock()
        ui.guard.child.target.pid = 11
        ui.guard.window.return_value = 100
        ui.uia = Mock()
        root = Mock(
            CurrentProcessId=0,
            CurrentNativeWindowHandle=100,
            CurrentClassName="",
            CurrentAutomationId="",
        )
        ui.uia.ElementFromHandle.return_value = root
        with patch("guardian.lge_native_auth.window_owner_pid") as owner:
            with redirect_stdout(io.StringIO()) as output:
                owner.return_value = 0
                with self.assertRaisesRegex(RuntimeError, "UIA_ROOT_NOT_READY"):
                    ui.root()
                ui.guard.verify.assert_called_once()
                self.assertIn("UIA_STALE_HWND", output.getvalue())
                for pid, win32_pid in ((0, 11), (0, 12), (12, 0), (12, 11)):
                    with self.subTest(pid=pid, owner=win32_pid):
                        root.CurrentProcessId = pid
                        owner.return_value = win32_pid
                        with self.assertRaisesRegex(RuntimeError, "UIA_ROOT_INVALID"):
                            ui.root()
                root.CurrentProcessId = 0
                owner.side_effect = OSError("fixture")
                with self.assertRaisesRegex(RuntimeError, "UIA_ROOT_INVALID"):
                    ui.root()
                owner.side_effect = None
                owner.return_value = 0
                ui.guard.verify.side_effect = RuntimeError("IDENTITY_CHANGED")
                with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
                    ui.root()


if __name__ == "__main__":
    unittest.main()
