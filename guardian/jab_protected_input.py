"""G06-31B1: спільний захищений запис ASCII у JAB; без Submit."""

import ctypes as c

MAX_FIELD = 128


def transfer_field(
    store,
    fence,
    verify,
    set_text,
    vm,
    ref,
    field,
    *,
    profile,
    clear=False,
):
    """Запис після перевірки контексту й PENDING; без натискання Login.

    ASCII-контракт D2. Викликач відповідає за перевірку форми та ref.
    Затирає власний нативний буфер, а не пам'ять Java або ОС.
    """
    if profile not in ("IB_GATEWAY", "TWS"):
        raise RuntimeError("TRANSFER_PROFILE_UNKNOWN")
    if field not in ("Username", "Password") or not fence.pending():
        raise RuntimeError("TRANSFER_BLOCKED")
    verify()

    def write(value):
        if len(value) > MAX_FIELD or any(not 32 <= x <= 126 for x in value):
            raise RuntimeError("INPUT_NOT_SUPPORTED")
        if not value and not clear:
            raise RuntimeError("EMPTY_INPUT")
        buffer = c.create_unicode_buffer(len(value) + 1)
        try:
            for index, item in enumerate(value):
                buffer[index] = chr(item)
            verify()
            if not fence.pending():
                raise RuntimeError("FENCE_PENDING_REQUIRED")
            return bool(set_text(vm, ref, buffer))
        finally:
            c.memset(c.addressof(buffer), 0, c.sizeof(buffer))

    if clear:
        return write(b"")
    with store.borrow(profile) as (user_view, password_view):
        return write(user_view if field == "Username" else password_view)
