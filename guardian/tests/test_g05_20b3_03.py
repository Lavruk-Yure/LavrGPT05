"""G05-20B3-03: гонки завершення старого Gateway; тільки моделі."""

import os
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

from guardian.recovery_smoke import diagnostic_code, wait_for_loss


class LossRaceTests(unittest.TestCase):
    def setUp(self):
        self.old = SimpleNamespace(pid=10)
        self.backend = Mock()
        self.adapter = Mock()
        self.adapter.lge.snapshot.return_value = []
        self.adapter.fence.pending.return_value = False
        self.initial = Mock(target=self.old, owner_pid=os.getpid(), owner=object())
        self.initial.api.read.return_value = self.initial.owner

    def run_loss(self):
        wait_for_loss(self.backend, self.adapter, self.initial,
                      clock=lambda: 0, pause=lambda _seconds: None)

    def test_inventory_race_then_absent(self):
        self.backend.snapshot.side_effect = [OSError(), []]
        self.run_loss()
        self.assertEqual(self.backend.snapshot.call_count, 2)
        self.initial.api.read.assert_called_once_with(self.initial.owner_pid)
        self.backend.start.assert_not_called()

    def test_identity_race_then_absent(self):
        self.backend.snapshot.side_effect = [[self.old], []]
        self.initial.verify.side_effect = OSError("PROCESS_NOT_ALIVE")
        self.run_loss()
        self.assertEqual(self.backend.snapshot.call_count, 2)
        self.initial.api.read.assert_called_once_with(self.initial.owner_pid)
        self.backend.start.assert_not_called()

    def test_recheck_still_present(self):
        self.backend.snapshot.side_effect = [[self.old], [self.old]]
        self.initial.verify.side_effect = OSError()
        with self.assertRaisesRegex(RuntimeError, "LOSS_RECHECK_NOT_EMPTY"):
            self.run_loss()
        self.backend.start.assert_not_called()

    def test_recheck_replacement(self):
        self.backend.snapshot.side_effect = [OSError(), [SimpleNamespace(pid=11)]]
        with self.assertRaisesRegex(RuntimeError, "LOSS_RECHECK_NOT_EMPTY"):
            self.run_loss()
        self.backend.start.assert_not_called()

    def test_recheck_inventory_failure(self):
        self.backend.snapshot.side_effect = [OSError(), OSError()]
        with self.assertRaisesRegex(RuntimeError, "LOSS_RECHECK_INVENTORY_FAILED"):
            self.run_loss()
        self.backend.start.assert_not_called()

    def test_owner_changed_blocks(self):
        self.backend.snapshot.side_effect = [OSError(), []]
        self.initial.api.read.return_value = object()
        with self.assertRaisesRegex(RuntimeError, "OWNER_CHANGED"):
            self.run_loss()
        self.backend.start.assert_not_called()

    def test_owner_unavailable_blocks(self):
        self.backend.snapshot.side_effect = [OSError(), []]
        self.initial.api.read.side_effect = OSError()
        with self.assertRaisesRegex(RuntimeError, "LOSS_RECHECK_OWNER_UNAVAILABLE"):
            self.run_loss()
        self.backend.start.assert_not_called()

    def test_identity_conflict_not_treated_as_loss(self):
        self.backend.snapshot.side_effect = [[self.old], []]
        self.initial.verify.side_effect = RuntimeError("IDENTITY_CHANGED")
        with self.assertRaisesRegex(RuntimeError, "IDENTITY_CHANGED"):
            self.run_loss()
        self.backend.snapshot.assert_called_once()
        self.backend.start.assert_not_called()

    def test_pending_during_recheck_blocks(self):
        self.backend.snapshot.side_effect = [OSError(), []]
        self.adapter.fence.pending.side_effect = [False, True]
        with self.assertRaisesRegex(RuntimeError, "PREFLIGHT_BLOCKED"):
            self.run_loss()
        self.backend.start.assert_not_called()

    def test_lge_during_recheck_blocks(self):
        self.backend.snapshot.side_effect = [OSError(), []]
        self.adapter.lge.snapshot.side_effect = [[], [object()]]
        with self.assertRaisesRegex(RuntimeError, "PREFLIGHT_BLOCKED"):
            self.run_loss()
        self.backend.start.assert_not_called()


class DiagnosticTests(unittest.TestCase):
    def test_known_code(self):
        self.assertEqual(diagnostic_code(RuntimeError("OWNER_CHANGED")),
                         "OWNER_CHANGED")

    def test_unknown_message_is_not_exposed(self):
        self.assertEqual(diagnostic_code(OSError("dummy-private-message")),
                         "UNCLASSIFIED_OS_ERROR")
        self.assertEqual(diagnostic_code(ValueError("dummy-private-message")),
                         "UNCLASSIFIED_ERROR")

    def test_interrupt(self):
        self.assertEqual(diagnostic_code(KeyboardInterrupt()),
                         "OPERATOR_INTERRUPT")


if __name__ == "__main__":
    unittest.main()
