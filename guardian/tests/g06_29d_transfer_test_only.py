"""G06-29D1 TEST_ONLY: передавання fixtures до буфера JAB, без submit."""
import ctypes as c

from guardian.jab_text_smoke import TEST_VALUES

PROFILE = 'TWS'


def transfer_fixture(store, fence, verify, set_text, vm, ref, name, *, clear=False):
    """Тільки синтетичні дані. У D1 set_text — модельний виклик."""
    if name not in TEST_VALUES:
        raise RuntimeError('TEST_FIELD_INVALID')
    if not fence.pending():
        raise RuntimeError('TEMP_FENCE_PENDING_REQUIRED')
    verify()

    def write(value):
        # Fixtures складаються з ASCII; не створюємо повний Unicode-рядок.
        buffer = c.create_unicode_buffer(len(value) + 1)
        try:
            for index, item in enumerate(value):
                buffer[index] = chr(item)
            verify()
            if not fence.pending():
                raise RuntimeError('TEMP_FENCE_PENDING_REQUIRED')
            return bool(set_text(vm, ref, buffer))
        finally:
            c.memset(c.addressof(buffer), 0, c.sizeof(buffer))

    if clear:
        return write(b'')
    with store.borrow(PROFILE) as (user_view, password_view):
        if (user_view != TEST_VALUES['Username'].encode('ascii')
                or password_view != TEST_VALUES['Password'].encode('ascii')):
            raise RuntimeError('SYNTHETIC_FIXTURE_REQUIRED')
        return write(user_view if name == 'Username' else password_view)
