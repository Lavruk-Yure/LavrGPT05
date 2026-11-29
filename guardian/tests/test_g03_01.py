"""G03-01 TEST_ONLY: пасивний inventory, без запуску або broker API."""

import unittest

from guardian.LGE_Guardian import observe
from guardian.process_monitor import ProcessIdentity


GATEWAY = r'C:\Jts\ibgateway\1050\ibgateway.exe'
LGE = r'D:\LGE\LGE.exe'
PROFILES = {'IB_GATEWAY': GATEWAY, 'TWS': None, 'LGE': LGE}


class FakeBackend:
    """Надає синтетичний inventory; не має API запуску процесів."""

    session_id = 2

    def __init__(self, entries, listener: str | None = 'LISTENING_OWNED'):
        self.entries = entries
        self.listener = listener
        self.listener_queries = []

    def snapshot(self):
        return self.entries

    def listener_status(self, port, pid):
        self.listener_queries.append((port, pid))
        if self.listener is None:
            raise OSError('Unavailable TCP table')
        return self.listener


class G0301Tests(unittest.TestCase):
    """Перевіряє точні стани та відсутність активних операцій."""

    def test_present(self):
        backend = FakeBackend([
            ProcessIdentity(12, GATEWAY.lower(), 2),
            ProcessIdentity(13, LGE, 2),
        ])
        self.assertEqual(observe(backend, PROFILES, 4002), [
            ('IB_GATEWAY', 'PRESENT', 12, 'LISTENING_OWNED'),
            ('TWS', 'NOT_CONFIGURED', None, None),
            ('LGE', 'PRESENT', 13, None),
        ])
        self.assertEqual(backend.listener_queries, [(4002, 12)])

    def test_absent(self):
        backend = FakeBackend([])
        self.assertEqual(observe(backend, PROFILES, 4002)[0][1], 'ABSENT')
        self.assertEqual(backend.listener_queries, [])

    def test_foreign_session(self):
        backend = FakeBackend([ProcessIdentity(12, GATEWAY, 3)])
        self.assertEqual(observe(backend, PROFILES, 4002)[0][1], 'CONFLICT')
        self.assertEqual(backend.listener_queries, [])

    def test_different_path(self):
        backend = FakeBackend([
            ProcessIdentity(12, r'C:\Other\ibgateway.exe', 2)
        ])
        self.assertEqual(observe(backend, PROFILES, 4002)[0][1], 'CONFLICT')

    def test_duplicate(self):
        backend = FakeBackend([
            ProcessIdentity(12, GATEWAY, 2), ProcessIdentity(13, GATEWAY, 2)
        ])
        self.assertEqual(observe(backend, PROFILES, 4002)[0][1], 'CONFLICT')

    def test_listener_unknown(self):
        backend = FakeBackend([ProcessIdentity(12, GATEWAY, 2)], None)
        self.assertEqual(observe(backend, PROFILES, 4002)[0][3], 'UNKNOWN')


if __name__ == '__main__':
    unittest.main()
