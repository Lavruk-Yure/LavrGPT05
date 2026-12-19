"""G07-05B-05G-04 TEST_ONLY: SQLite fence та Paper UI без дій."""

import io
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import closing, nullcontext, redirect_stdout
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock, patch

from guardian import tws_fence_recovery as recovery
from guardian.auth_fence import AuthFence
from guardian.process_identity import IdentityGuard, NativeIdentity
from guardian.process_monitor import ProcessIdentity
from guardian.tests.test_g02 import FakeAPI
from guardian.tests.test_g06_30b10 import FakeJAB
from guardian.windows_backend import WindowsBackend

TWS_PATH = r'C:\Jts\tws.exe'
GATEWAY_PATH = r'C:\Jts\ibgateway.exe'
LGE_PATH = r'D:\LGE\LGE.exe'
PAPER_MARKERS = frozenset({'simulated trading', 'mosaic', 'new window'})


class TwsPaperSnapshotTests(unittest.TestCase):
    def setUp(self):
        self.owner = NativeIdentity(os.getpid(), sys.executable, 2, 1, b'sid')
        pid = self.owner.pid + 1
        self.target = NativeIdentity(pid, TWS_PATH, 2, 2, b'sid')
        self.identity = Mock()
        self.identity.read.side_effect = self.read_identity
        self.api = FakeAPI()
        self.api.items.append(ProcessIdentity(pid, TWS_PATH, 2))
        self.session_id = 2
        self.backend = WindowsBackend(
            (TWS_PATH, GATEWAY_PATH, LGE_PATH), api=self.api,
            session_provider=lambda: self.session_id,
        )
        self.guard = IdentityGuard(self.identity, 'TWS', TWS_PATH, pid)
        self.bridge = Mock()
        self.windows = Mock(return_value=(101,))
        self.proof = recovery.TwsPaperSnapshot(
            self.backend, self.guard, TWS_PATH, self.bridge, windows=self.windows,
        )

    def read_identity(self, pid):
        if pid == self.owner.pid:
            return self.owner
        if pid == self.target.pid:
            return self.target
        raise OSError('MISSING_FIXTURE_PROCESS')

    def snapshot(self, markers=PAPER_MARKERS):
        # DATA не натискається; READY/PRIMARY тут навмисно не перевіряємо.
        with patch.object(recovery.ready, 'scan', return_value=nullcontext(
            (1, (23,), markers, ()),
        )) as scan:
            result = self.proof()
            scan.assert_called_once_with(self.bridge, 101, 'data')
        self.bridge.click.assert_not_called()
        self.bridge.write.assert_not_called()
        return result

    def test_authenticated_paper_snapshot(self):
        self.assertEqual(self.snapshot(), (self.target, 101))
        self.assertEqual(self.windows.call_count, 2)

    def test_native_tree_model_no_click_or_retained_refs(self):
        for login in (False, True):
            with self.subTest(login=login):
                bridge = FakeJAB(login=login)
                self.proof.bridge = bridge
                self.windows.return_value = (1,)
                if login:
                    with self.assertRaisesRegex(
                        RuntimeError, 'AUTHENTICATED_PAPER_REQUIRED',
                    ):
                        self.proof()
                else:
                    self.assertEqual(self.proof(), (self.target, 1))
                self.assertEqual(bridge.clicks, [])
                self.assertEqual(bridge.outstanding, 0)

    def test_login_live_or_missing_marker_blocks(self):
        for markers in (
            PAPER_MARKERS | {'paper log in'},
            PAPER_MARKERS - {'simulated trading'},
            PAPER_MARKERS - {'mosaic'},
            PAPER_MARKERS - {'new window'},
        ):
            with self.subTest(markers=markers):
                with self.assertRaisesRegex(
                    RuntimeError, 'AUTHENTICATED_PAPER_REQUIRED',
                ):
                    self.snapshot(markers)
        self.bridge.click.assert_not_called()

    def test_window_change_or_multiple_windows_blocks(self):
        self.windows.return_value = (101, 102)
        with self.assertRaisesRegex(RuntimeError, 'WINDOW_COUNT_INVALID'):
            self.snapshot()
        self.windows.side_effect = [(101,), (102,)]
        with self.assertRaisesRegex(RuntimeError, 'AUTHENTICATED_UI_CHANGED'):
            self.snapshot()
        self.bridge.click.assert_not_called()

    def test_inventory_conflict_blocks_before_scanning(self):
        for other_path in (TWS_PATH, GATEWAY_PATH, LGE_PATH):
            with self.subTest(other_path=other_path):
                self.api.items.append(
                    ProcessIdentity(self.target.pid + 1, other_path, 2),
                )
                with patch.object(recovery.ready, 'scan') as scan:
                    with self.assertRaisesRegex(
                        RuntimeError, 'TARGET_ABSENT_OR_AMBIGUOUS',
                    ):
                        self.proof()
                    scan.assert_not_called()
                self.api.items.pop()

    def test_identity_reuse_after_scan_blocks(self):
        def changed(*_args):
            self.target = replace(self.target, created=99)
            return nullcontext((1, (23,), PAPER_MARKERS, ()))

        with patch.object(recovery.ready, 'scan', side_effect=changed):
            with self.assertRaisesRegex(RuntimeError, 'IDENTITY_CHANGED'):
                self.proof()
        self.bridge.click.assert_not_called()

    def test_owner_or_session_change_blocks(self):
        self.session_id = 3
        with self.assertRaisesRegex(RuntimeError, 'TWS_CONTEXT_DENIED'):
            self.snapshot()
        self.session_id = 2
        self.owner = replace(self.owner, created=99)
        with self.assertRaisesRegex(RuntimeError, 'IDENTITY_CHANGED'):
            self.snapshot()


class TwsFenceRecoveryTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        env = patch.dict(os.environ, {'LOCALAPPDATA': temp.name})
        env.start()
        self.addCleanup(env.stop)
        self.fence = recovery.TwsOperatorFence()
        self.fence.path.parent.mkdir(parents=True)
        self.fence.provision()
        with self.fence:
            self.fence.arm()
            self.fence.claim_submission()
        self.proof = Mock(return_value=(42, 101))
        self.confirm = Mock(return_value=True)

    def recover_pending(self):
        return self.fence.recover(
            self.proof, confirm=self.confirm, pause=lambda _: None,
        )

    def archives(self):
        return list(self.fence.path.parent.glob('auth_fence.pending.*.sqlite3'))

    def test_archive_before_clear_only_tws(self):
        root = Path(os.environ['LOCALAPPDATA']) / 'LGEGuardian'
        other_fences = [
            AuthFence(root / 'PaperAuthTest'), AuthFence(root / 'LGELogin'),
        ]
        for other in other_fences:
            other.path.parent.mkdir()
            other.provision()
            with other:
                other.arm()
        with self.fence:
            archive = self.recover_pending()
            self.assertEqual(self.proof.call_count, 4)
            self.confirm.assert_called_once_with()
            self.assertFalse(self.fence.pending())
            self.assertEqual(self.archives(), [archive])
            with closing(sqlite3.connect(archive)) as copy:
                self.assertEqual(copy.execute('SELECT * FROM fence').fetchall(),
                                 [(1, 1)])
        for other in other_fences:
            with other:
                self.assertTrue(other.pending())
        with recovery.TwsOperatorFence() as current:
            self.assertFalse(current.pending())
        with self.fence:
            with self.assertRaisesRegex(
                RuntimeError, 'INHERITED_TWS_PENDING_REQUIRED',
            ):
                self.recover_pending()
        self.assertEqual(self.archives(), [archive])

    def test_operator_decline_keeps_pending(self):
        with self.fence:
            for decision in (False, 1):
                with self.subTest(decision=decision):
                    self.confirm.return_value = decision
                    with self.assertRaisesRegex(
                        RuntimeError, 'OPERATOR_CONFIRMATION_REQUIRED',
                    ):
                        self.recover_pending()
                    self.assertTrue(self.fence.pending())
        self.assertEqual(self.archives(), [])

    def test_no_paper_proof_keeps_pending(self):
        self.proof.return_value = None
        with self.fence:
            with self.assertRaisesRegex(
                RuntimeError, 'AUTHENTICATED_PAPER_REQUIRED',
            ):
                self.recover_pending()
            self.assertTrue(self.fence.pending())
        self.confirm.assert_not_called()
        self.assertEqual(self.archives(), [])

    def test_window_change_before_archive_keeps_pending(self):
        self.proof.side_effect = [(42, 101), (42, 101), (42, 102)]
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'AUTHENTICATED_UI_CHANGED'):
                self.recover_pending()
            self.assertTrue(self.fence.pending())
        self.assertEqual(self.archives(), [])

    def test_window_change_after_archive_keeps_pending(self):
        self.proof.side_effect = [(42, 101), (42, 101), (42, 101), (42, 102)]
        with self.fence:
            with self.assertRaisesRegex(RuntimeError, 'AUTHENTICATED_UI_CHANGED'):
                self.recover_pending()
            self.assertTrue(self.fence.pending())
        self.assertEqual(len(self.archives()), 1)

    def test_archive_error_keeps_pending(self):
        with self.fence:
            with patch.object(self.fence, 'archive_pending', side_effect=OSError):
                with self.assertRaises(OSError):
                    self.recover_pending()
            self.assertTrue(self.fence.pending())

    def test_current_owner_cannot_use_operator_recovery(self):
        with self.fence:
            self.recover_pending()
            self.fence.arm()
            with self.assertRaisesRegex(
                RuntimeError, 'INHERITED_TWS_PENDING_REQUIRED',
            ):
                self.recover_pending()
            self.assertTrue(self.fence.pending())

    def test_cli_failure_redacts_raw_error(self):
        output = io.StringIO()
        with (
            patch.object(recovery, 'run', side_effect=RuntimeError('PRIVATE_UI')),
            redirect_stdout(output),
        ):
            self.assertEqual(recovery.main(['--pid', '42']), 2)
        self.assertNotIn('PRIVATE_UI', output.getvalue())
        self.assertIn('DO_NOT_DELETE_FENCE', output.getvalue())


if __name__ == '__main__':
    unittest.main()
