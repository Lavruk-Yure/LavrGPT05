"""G07-05B-03D1 TEST_ONLY: спільний контекст, лише модельні I/O."""

import ntpath
import unittest
from dataclasses import replace
from unittest.mock import Mock

from guardian.process_identity import IdentityGuard, NativeIdentity
from guardian.process_monitor import ProcessIdentity
from guardian.recovery_coexistence import BrokerCoexistence
from guardian.recovery_native_session import GATEWAY, TWS

PATHS = {GATEWAY: r'C:\Jts\ibgateway.exe', TWS: r'C:\Jts\tws.exe',
         'LGE': r'D:\LGE\LGE.exe'}


class CoexistenceTests(unittest.TestCase):
    def setUp(self):
        self.entries = []
        self.identities = {
            1: NativeIdentity(1, r'C:\Guardian.exe', 2, 1, b'user'),
        }
        self.links = {}
        self.session = 2
        self.api = Mock()
        self.api.inventory.side_effect = self.inventory
        self.api.parent_pids.side_effect = lambda: dict(self.links)
        self.identity = Mock()
        self.identity.read.side_effect = self.identities.__getitem__

    def inventory(self, names):
        self.assertEqual(names, {'ibgateway.exe', 'tws.exe', 'lge.exe'})
        return list(self.entries)

    def add(self, pid, profile, *, session=2, sid=b'user', path=None):
        executable = PATHS[profile] if path is None else path
        self.entries.append(ProcessIdentity(pid, executable, session))
        self.identities[pid] = NativeIdentity(pid, executable, session, pid, sid)

    def lge(self):
        self.add(10, 'LGE')
        self.add(11, 'LGE')
        self.links.update({10: 8, 11: 10})

    def context(self, profile):
        return BrokerCoexistence(
            profile, PATHS, api=self.api, identity_api=self.identity,
            session_provider=lambda: self.session, owner_pid=1,
        )

    def broker(self, profile):
        self.add(20, profile)
        return IdentityGuard(self.identity, profile, PATHS[profile], 20, owner_pid=1)

    def test_valid_lge_and_selected_broker_for_both_profiles(self):
        for profile in (GATEWAY, TWS):
            for present in (False, True):
                with self.subTest(profile=profile, lge=present):
                    self.entries.clear()
                    if present:
                        self.lge()
                    context = self.context(profile)
                    self.assertIsNone(context.verify())
                    guard = self.broker(profile)
                    self.assertEqual(context.verify(guard), guard.target)
                    # Модель повторної незалежної перевірки контексту.
                    worker_context = self.context(profile)
                    self.assertEqual(worker_context.verify(guard), guard.target)
                    with self.assertRaisesRegex(RuntimeError, 'BROKER_ALREADY_PRESENT'):
                        context.verify()
                    self.entries.pop()
                    with self.assertRaisesRegex(
                        RuntimeError, 'BROKER_IDENTITY_MISMATCH',
                    ):
                        context.verify(guard)

    def test_invalid_group_and_other_broker_block(self):
        for profile, other in ((GATEWAY, TWS), (TWS, GATEWAY)):
            with self.subTest(profile=profile):
                self.entries.clear()
                self.lge()
                context = self.context(profile)
                self.add(30, other)
                with self.assertRaisesRegex(RuntimeError, 'BROKER_CONTEXT_CONFLICT'):
                    context.verify()
                self.entries.pop()
                other_path = ntpath.join(r'C:\Other', ntpath.basename(PATHS[profile]))
                self.add(30, profile, path=other_path)
                with self.assertRaisesRegex(RuntimeError, 'BROKER_CONTEXT_CONFLICT'):
                    context.verify()
                self.entries.pop()
                self.add(30, 'LGE')
                with self.assertRaisesRegex(
                    RuntimeError, 'COEXISTENCE_INVENTORY_INVALID',
                ):
                    self.context(profile)
                self.entries.pop()
                self.identities[11] = replace(self.identities[11], sid=b'other')
                with self.assertRaisesRegex(RuntimeError, 'FOREIGN_USER'):
                    self.context(profile)
                self.identities[11] = replace(self.identities[11], sid=b'user')
                self.entries[1] = replace(self.entries[1], session_id=3)
                with self.assertRaisesRegex(
                    RuntimeError, 'COEXISTENCE_INVENTORY_INVALID',
                ):
                    self.context(profile)

    def test_group_change_and_pid_reuse_block(self):
        context = self.context(GATEWAY)
        self.lge()
        with self.assertRaisesRegex(RuntimeError, 'LGE_GROUP_CHANGED'):
            context.verify()
        context = self.context(GATEWAY)
        self.identities[11] = replace(self.identities[11], created=100)
        with self.assertRaisesRegex(RuntimeError, 'IDENTITY_CHANGED'):
            context.verify()
        self.identities[11] = replace(self.identities[11], created=11)
        self.links[11] = 8
        with self.assertRaisesRegex(RuntimeError, 'LGE_PARENT_LINK_INVALID'):
            context.verify()
        self.links[11] = 10
        self.entries.clear()
        with self.assertRaisesRegex(RuntimeError, 'LGE_GROUP_CHANGED'):
            context.verify()

    def test_selected_broker_and_inventory_races_block(self):
        self.lge()
        context = self.context(TWS)
        guard = self.broker(TWS)
        self.add(21, TWS)
        with self.assertRaisesRegex(RuntimeError, 'COEXISTENCE_INVENTORY_INVALID'):
            context.verify(guard)
        self.entries.pop()
        self.identities[20] = replace(self.identities[20], created=99)
        with self.assertRaisesRegex(RuntimeError, 'IDENTITY_CHANGED'):
            context.verify(guard)
        self.identities[20] = replace(guard.target, sid=b'other')
        with self.assertRaisesRegex(RuntimeError, 'FOREIGN_USER'):
            context.verify(guard)
        self.identities[20] = guard.target
        self.session = 3
        with self.assertRaisesRegex(RuntimeError, 'OWNER_CHANGED'):
            context.verify(guard)
        self.session = 2
        scans = 0

        def changed(names):
            nonlocal scans
            scans += 1
            if scans == 3:
                self.add(30, GATEWAY)
            return self.inventory(names)

        self.api.inventory.side_effect = OSError('FIXTURE_INVENTORY_UNAVAILABLE')
        with self.assertRaises(OSError):
            context.verify(guard)
        self.api.inventory.side_effect = changed
        with self.assertRaisesRegex(RuntimeError, 'BROKER_CONTEXT_CONFLICT'):
            context.verify(guard)


if __name__ == '__main__':
    unittest.main()
