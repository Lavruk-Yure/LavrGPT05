"""G06-30C2 TEST_ONLY: SubmitModel з реальним тимчасовим AuthFence.

Identity, форма, введення і натискання залишаються моделями.
Без JAB, credentials, брокерських запитів та production-сховища.
"""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from guardian.auth_fence import AuthFence
from guardian.tests.test_g06_30c1 import FIELDS, LIVE, SNAPSHOT, SubmitModel


class RealFenceSubmitTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory(prefix='lge-g06-30c2-')
        self.addCleanup(folder.cleanup)
        self.directory = Path(folder.name)
        self.fence = AuthFence(self.directory)
        self.fence.provision()
        self.model = SubmitModel(self.fence)
        self.verify = Mock()
        self.observe = Mock(return_value=SNAPSHOT)
        self.click = Mock(side_effect=self.mock_click)

    def mock_click(self, _ref):
        self.assertTrue(self.fence.pending())
        return True

    def prepare(self):
        self.assertTrue(self.model.begin(True))
        self.assertTrue(self.fence.pending())
        self.assertTrue(self.model.confirm_input(True))

    def submit(self):
        return self.model.submit(self.verify, self.observe, self.click)

    def assert_reopened_pending(self):
        with AuthFence(self.directory) as reopened:
            self.assertTrue(reopened.pending())
            new_model = SubmitModel(reopened)
            self.assertFalse(new_model.begin(True))
            self.assertFalse(new_model.confirm_input(True))
            self.assertFalse(new_model.submit(self.verify, self.observe, self.click))

    def test_no_permission_leaves_clear(self):
        with self.fence:
            self.assertFalse(self.model.begin(False))
            self.assertFalse(self.submit())
            self.assertFalse(self.fence.pending())
        self.click.assert_not_called()
        with AuthFence(self.directory) as reopened:
            self.assertFalse(reopened.pending())

    def test_submit_once_pending_survives_reopen(self):
        with self.fence:
            self.prepare()
            self.assertTrue(self.submit())
            self.assertFalse(self.submit())
            self.assertFalse(SubmitModel(self.fence).begin(True))
        self.assert_reopened_pending()
        self.click.assert_called_once_with(SNAPSHOT[2])

    def test_input_failed_keeps_pending(self):
        with self.fence:
            self.assertTrue(self.model.begin(True))
            self.assertFalse(self.model.confirm_input(False))
            self.assertFalse(self.model.confirm_input(True))
            self.assertFalse(self.submit())
        self.assert_reopened_pending()
        self.click.assert_not_called()

    def test_live_after_arm_keeps_pending(self):
        with self.fence:
            self.prepare()
            self.observe.return_value = LIVE, FIELDS, SNAPSHOT[2], ('click',)
            self.assertFalse(self.submit())
            self.assertFalse(self.submit())
        self.assert_reopened_pending()
        self.click.assert_not_called()

    def test_click_exception_keeps_pending(self):
        def fail(ref):
            self.mock_click(ref)
            raise RuntimeError('MOCK_CLICK_ERROR')

        with self.fence:
            self.prepare()
            self.click.side_effect = fail
            with self.assertRaisesRegex(RuntimeError, 'MOCK_CLICK_ERROR'):
                self.submit()
            self.assertFalse(self.submit())
        self.assert_reopened_pending()
        self.click.assert_called_once_with(SNAPSHOT[2])

    def test_click_false_keeps_pending(self):
        with self.fence:
            self.prepare()
            self.click.side_effect = None
            self.click.return_value = False
            self.assertFalse(self.submit())
            self.assertFalse(self.submit())
        self.assert_reopened_pending()
        self.click.assert_called_once_with(SNAPSHOT[2])

    def test_lost_pending_before_submit_blocks(self):
        with self.fence:
            self.prepare()
            # Лише синтетична втрата PENDING у тимчасовому сховищі.
            self.fence.resolve_ready()
            self.assertFalse(self.fence.pending())
            self.assertFalse(self.submit())
            self.assertFalse(self.submit())
        self.click.assert_not_called()
        self.observe.assert_not_called()

    def test_reopened_owner_cannot_resolve(self):
        with self.fence:
            self.prepare()
            self.assertTrue(self.submit())
        with AuthFence(self.directory) as reopened:
            self.assertTrue(reopened.pending())
            with self.assertRaisesRegex(RuntimeError, 'FENCE_OPERATOR_REQUIRED'):
                reopened.resolve_ready()
        self.assert_reopened_pending()
        self.click.assert_called_once_with(SNAPSHOT[2])


if __name__ == '__main__':
    unittest.main()
