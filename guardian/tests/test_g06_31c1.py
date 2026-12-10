"""G06-31C1: production Submit, реальний TEMP_ONLY AuthFence, Mock UI."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from guardian.auth_fence import AuthFence
from guardian.tests.test_g06_30c1 import SNAPSHOT
from guardian.tws_protected_submit import ProtectedSubmit


class ProductionSubmitTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.fence = AuthFence(Path(directory))
        self.fence.provision()
        self.enterContext(self.fence)
        self.transaction = ProtectedSubmit(self.fence)
        self.verify = Mock()
        self.observe = Mock(return_value=SNAPSHOT)
        self.click = Mock(return_value=True)

    def prepare(self):
        self.assertTrue(self.transaction.begin(True))
        self.assertTrue(self.transaction.confirm_input(True))

    def submit(self):
        return self.transaction.submit(self.verify, self.observe, self.click)

    def test_truthy_permission_not_enough(self):
        self.assertFalse(self.transaction.begin(1))
        self.assertFalse(self.fence.pending())
        self.assertFalse(self.submit())
        self.observe.assert_not_called()
        self.click.assert_not_called()

    def test_observation_failure_consumes_attempt(self):
        self.prepare()
        self.observe.side_effect = RuntimeError('OBSERVATION_FAILED')
        with self.assertRaisesRegex(RuntimeError, 'OBSERVATION_FAILED'):
            self.submit()
        self.observe.side_effect = None
        self.assertFalse(self.submit())
        self.observe.assert_called_once()
        self.click.assert_not_called()
        self.assertTrue(self.fence.pending())

    def test_changed_snapshot_consumes_attempt(self):
        self.prepare()
        self.observe.side_effect = [
            SNAPSHOT, (*SNAPSHOT[:2], 8, SNAPSHOT[3]),
        ]
        self.assertFalse(self.submit())
        self.observe.side_effect = None
        self.assertFalse(self.submit())
        self.assertEqual(self.observe.call_count, 2)
        self.click.assert_not_called()
        self.assertTrue(self.fence.pending())

    def test_reentrant_submit_blocked(self):
        self.prepare()

        def action(_route):
            self.assertTrue(self.fence.pending())
            self.assertFalse(self.submit())
            return True

        self.click.side_effect = action
        self.assertTrue(self.submit())
        self.assertFalse(self.submit())
        self.click.assert_called_once_with(SNAPSHOT[2])
        self.assertTrue(self.fence.pending())


if __name__ == '__main__':
    unittest.main()
