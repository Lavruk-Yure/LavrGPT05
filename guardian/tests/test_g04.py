"""G04 TEST_ONLY: життєвий цикл синтетичних буферів, без IBKR."""

import copy
import json
import pickle
import unittest

from guardian.guardian_credentials import CredentialStore


class G04Tests(unittest.TestCase):
    """Перевіряє RAM_ONLY без реальної авторизації."""

    def setUp(self) -> None:
        self.store = CredentialStore()
        self.addCleanup(self.store.close)

    def put_dummy(self, profile: str = 'IB_GATEWAY') -> None:
        self.store.put(profile, bytearray(b'u'), bytearray(b'p'))

    def test_empty_initial_state(self):
        self.assertFalse(self.store.has_credentials('IB_GATEWAY'))
        self.assertFalse(self.store.has_credentials('TWS'))
        with self.assertRaises(LookupError):
            with self.store.borrow('IB_GATEWAY'):
                self.fail('Unexpected credential access')

    def test_consumes_input_buffers(self):
        username, password = bytearray(b'u'), bytearray(b'p')
        self.store.put('IB_GATEWAY', username, password)
        self.assertEqual(username, bytearray(1))
        self.assertEqual(password, bytearray(1))
        with self.store.borrow('IB_GATEWAY') as (user_view, password_view):
            self.assertEqual(user_view, b'u')
            self.assertEqual(password_view, b'p')
            self.assertTrue(user_view.readonly)
            self.assertTrue(password_view.readonly)
        with self.assertRaises(ValueError):
            _ = password_view.nbytes

    def test_independent_profiles(self):
        self.put_dummy()
        self.store.put('TWS', bytearray(b'v'), bytearray(b'q'))
        self.store.clear('IB_GATEWAY')
        self.assertFalse(self.store.has_credentials('IB_GATEWAY'))
        with self.store.borrow('TWS') as (user_view, password_view):
            self.assertEqual(user_view, b'v')
            self.assertEqual(password_view, b'q')

    def test_lge_profile_rejected_and_inputs_wiped(self):
        username, password = bytearray(b'u'), bytearray(b'p')
        with self.assertRaises(ValueError):
            self.store.put('LGE', username, password)
        self.assertEqual(username, bytearray(1))
        self.assertEqual(password, bytearray(1))

    def test_shared_input_buffer_rejected(self):
        buffer = bytearray(b'x')
        with self.assertRaises(ValueError):
            self.store.put('IB_GATEWAY', buffer, buffer)
        self.assertEqual(buffer, bytearray(1))
        self.assertFalse(self.store.has_credentials('IB_GATEWAY'))

    def test_invalid_replacement_preserves_existing_entry(self):
        self.put_dummy()
        for invalid in (bytearray(), bytearray(b'\x00')):
            username = bytearray(b'v')
            with self.assertRaises(ValueError):
                self.store.put('IB_GATEWAY', username, invalid)
            self.assertEqual(username, bytearray(1))
            self.assertEqual(invalid, bytearray(len(invalid)))
        with self.store.borrow('IB_GATEWAY') as (_, password_view):
            self.assertEqual(password_view, b'p')

    def test_replacement_wipes_previous_storage(self):
        self.put_dummy()
        with self.store.borrow('IB_GATEWAY') as (_, password_view):
            old_view = password_view[:]
        # Навмисно зберігаємо представлення тільки для перевірки затирання.
        with old_view:
            self.store.put('IB_GATEWAY', bytearray(b'v'), bytearray(b'q'))
            self.assertEqual(old_view, b'\x00')
        with self.store.borrow('IB_GATEWAY') as (_, password_view):
            self.assertEqual(password_view, b'q')

    def test_clear_wipes_storage(self):
        self.put_dummy()
        with self.store.borrow('IB_GATEWAY') as (user_view, password_view):
            old_user, old_password = user_view[:], password_view[:]
        with old_user, old_password:
            self.store.clear('IB_GATEWAY')
            self.assertEqual(old_user, b'\x00')
            self.assertEqual(old_password, b'\x00')
        self.assertFalse(self.store.has_credentials('IB_GATEWAY'))

    def test_close_wipes_all_and_cannot_reopen(self):
        self.put_dummy()
        self.put_dummy('TWS')
        with self.store.borrow('TWS') as (_, password_view):
            old_view = password_view[:]
        with old_view:
            self.store.close()
            self.assertEqual(old_view, b'\x00')
        self.assertFalse(self.store.has_credentials('TWS'))
        self.assertFalse(self.store.has_credentials('IB_GATEWAY'))
        with self.assertRaises(RuntimeError):
            self.put_dummy()
        self.store.close()

    def test_context_exit_on_exception_clears(self):
        with self.assertRaises(RuntimeError):
            with self.store:
                self.put_dummy()
                raise RuntimeError('Synthetic failure')
        self.assertFalse(self.store.has_credentials('IB_GATEWAY'))

    def test_borrow_failure_releases_lease(self):
        self.put_dummy()
        with self.assertRaises(RuntimeError):
            with self.store.borrow('IB_GATEWAY'):
                raise RuntimeError('Synthetic failure')
        self.store.clear('IB_GATEWAY')
        self.assertFalse(self.store.has_credentials('IB_GATEWAY'))

    def test_mutation_rejected_during_borrow(self):
        self.put_dummy()
        with self.store.borrow('IB_GATEWAY') as (_, password_view):
            with self.assertRaises(RuntimeError):
                self.store.clear('IB_GATEWAY')
            with self.assertRaises(RuntimeError):
                self.put_dummy()
            with self.assertRaises(RuntimeError):
                self.store.close()
            self.assertEqual(password_view, b'p')

    def test_no_serialization_or_copy(self):
        self.put_dummy()
        self.assertEqual(repr(self.store), '<CredentialStore RAM_ONLY>')
        with self.assertRaises(TypeError):
            vars(self.store)
        for operation in (pickle.dumps, json.dumps, copy.copy, copy.deepcopy):
            with self.assertRaises(TypeError):
                operation(self.store)


if __name__ == '__main__':
    unittest.main()
