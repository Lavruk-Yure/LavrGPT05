"""G06-30D2: автономні тести нового змінного буфера. Без Windows/JAB."""

import ctypes as c
import unittest
from contextlib import contextmanager
from unittest.mock import Mock

from guardian.tests.g06_30d2_native_test_only import transfer, wipe


class TransferTests(unittest.TestCase):
    def setUp(self):
        self.fence = Mock()
        self.fence.pending.return_value = True
        self.verify = Mock()
        self.buffers = []
        self.user = bytearray(b'test-user')
        self.password = bytearray(b'test-secret')
        self.expected = 'test-user'
        self.writer = Mock(side_effect=self.receive)
        self.addCleanup(wipe, self.user)
        self.addCleanup(wipe, self.password)

    @contextmanager
    def borrow(self, profile):
        self.assertEqual(profile, 'TWS')
        with memoryview(self.user) as user, memoryview(self.password) as password:
            yield user, password

    def receive(self, vm, ref, buffer):
        self.assertEqual((vm, ref), (1, 2))
        self.buffers.append(buffer)
        self.assertEqual(buffer.value, self.expected)
        return True

    def write(self, field='Username', *, clear=False):
        return transfer(
            self, self.fence, self.verify, self.writer, 1, 2, field, clear=clear,
        )

    def assert_wiped(self):
        self.assertTrue(self.buffers)
        for buffer in self.buffers:
            self.assertEqual(
                c.string_at(c.addressof(buffer), c.sizeof(buffer)),
                bytes(c.sizeof(buffer)),
            )

    def test_username_password(self):
        self.assertTrue(self.write())
        self.expected = 'test-secret'
        self.assertTrue(self.write('Password'))
        self.assertEqual(self.writer.call_count, 2)
        self.assert_wiped()

    def test_clear(self):
        self.expected = ''
        self.assertTrue(self.write('Password', clear=True))
        self.assert_wiped()

    def test_exception_wipes(self):
        def fail(vm, ref, buffer):
            self.receive(vm, ref, buffer)
            raise RuntimeError('TEST_ERROR')

        self.writer.side_effect = fail
        with self.assertRaisesRegex(RuntimeError, 'TEST_ERROR'):
            self.write()
        self.assert_wiped()

    def test_false_wipes(self):
        def fail(vm, ref, buffer):
            self.receive(vm, ref, buffer)
            return False

        self.writer.side_effect = fail
        self.assertFalse(self.write())
        self.assert_wiped()

    def test_missing_pending_blocks(self):
        self.fence.pending.return_value = False
        with self.assertRaisesRegex(RuntimeError, 'TRANSFER_BLOCKED'):
            self.write()
        self.writer.assert_not_called()

    def test_lost_pending_blocks(self):
        self.fence.pending.side_effect = [True, False]
        with self.assertRaisesRegex(RuntimeError, 'FENCE_PENDING_REQUIRED'):
            self.write()
        self.writer.assert_not_called()

    def test_invalid_ascii_blocks(self):
        self.user[0] = 255
        with self.assertRaisesRegex(RuntimeError, 'INPUT_NOT_SUPPORTED'):
            self.write()
        self.writer.assert_not_called()

    def test_empty_blocks(self):
        self.user.clear()
        with self.assertRaisesRegex(RuntimeError, 'EMPTY_INPUT'):
            self.write()
        self.writer.assert_not_called()

    def test_oversize_blocks(self):
        self.user.extend(b'x' * 128)
        with self.assertRaisesRegex(RuntimeError, 'INPUT_NOT_SUPPORTED'):
            self.write()
        self.writer.assert_not_called()

    def test_unknown_field_blocks(self):
        with self.assertRaisesRegex(RuntimeError, 'TRANSFER_BLOCKED'):
            self.write('Other')
        self.writer.assert_not_called()


if __name__ == '__main__':
    unittest.main()
