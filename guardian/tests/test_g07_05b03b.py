"""TEST_ONLY: реальний WindowsBackend з підставним launcher; без native I/O."""

import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from guardian.auth_fence import AuthFence
from guardian.recovery_native_gate import NativeDispatchGate
from guardian.recovery_permission import ActionDenied, RecoveryPermission
from guardian.tests.test_g02 import FakeAPI, FakeChild
from guardian.windows_backend import WindowsBackend
from guardian.worker_ipc import wipe


class NativeGateTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.fence = AuthFence(self.directory)
        self.fence.provision()
        self.permission = RecoveryPermission()
        self.lease = self.permission.enable()
        self.launcher = Mock(side_effect=lambda args, **_kw: FakeChild(args))
        self.worker = Mock(side_effect=self.exchange_fixture)
        self.gate = NativeDispatchGate(
            self.permission, self.lease, self.fence,
            launcher=self.launcher, exchange=self.worker,
        )
        self.command = Mock(return_value=['TEST_ONLY'])

    @staticmethod
    def exchange_fixture(frame, _factory, _deadline):
        wipe(frame)
        return 0

    def backend(self, name):
        path = self.directory / name
        path.touch()
        api = FakeAPI()
        backend = WindowsBackend(
            [str(path)], launch_paths=[str(path)], api=api,
            session_provider=lambda: 2, launcher=self.gate.launch,
        )
        return backend, str(path), api

    def submit(self):
        frame = bytearray(b'fixture')
        try:
            return self.gate.exchange(frame, self.command, 123.0)
        finally:
            self.assertEqual(frame, bytearray(len(frame)))

    def test_two_recoveries_per_profile(self):
        for name in ('ibgateway.exe', 'tws.exe'):
            with self.subTest(profile=name):
                directory = self.directory / name.removesuffix('.exe')
                directory.mkdir()
                profile_fence = AuthFence(directory)
                profile_fence.provision()
                permission = RecoveryPermission()
                gate = NativeDispatchGate(
                    permission, permission.enable(), profile_fence,
                    launcher=self.launcher, exchange=self.worker,
                )
                path = directory / name
                path.touch()
                backend = WindowsBackend(
                    [str(path)], launch_paths=[str(path)], api=FakeAPI(),
                    session_provider=lambda: 2, launcher=gate.launch,
                )
                with profile_fence:
                    for _ in range(2):
                        backend.start(str(path))
                        profile_fence.arm()
                        frame = bytearray(b'fixture')
                        self.assertEqual(gate.exchange(frame, self.command, 123.0), 0)
                        self.assertEqual(frame, bytearray(len(frame)))
                        self.assertTrue(profile_fence.pending())
                        profile_fence.resolve_ready()  # Модель доказу READY.
                        backend.children[0].dead = True
                    self.assertFalse(profile_fence.pending())
        self.assertEqual(self.launcher.call_count, 4)
        self.assertEqual(self.worker.call_count, 4)

    def test_stop_at_dispatch_denies_launch_and_worker(self):
        with self.fence:
            backend, path, api = self.backend('tws.exe')
            original = api.inventory

            def inventory(names):
                self.permission.stop()
                return original(names)

            api.inventory = inventory
            with self.assertRaises(ActionDenied):
                backend.start(path)
            self.fence.arm()
            with self.assertRaises(ActionDenied):
                self.submit()
            self.assertTrue(self.fence.pending())
        self.launcher.assert_not_called()
        self.worker.assert_not_called()
        self.command.assert_not_called()

    def test_duplicate_and_inherited_pending_block(self):
        with self.fence:
            self.fence.arm()
            self.assertEqual(self.submit(), 0)
            with self.assertRaisesRegex(RuntimeError, 'FENCE_SUBMISSION_NOT_OWNED'):
                self.submit()
            self.assertTrue(self.fence.pending())
        self.worker.assert_called_once()
        permission = RecoveryPermission()
        gate = NativeDispatchGate(
            permission, permission.enable(), self.fence,
            launcher=self.launcher, exchange=self.worker,
        )
        with self.fence:
            frame = bytearray(b'fixture')
            with self.assertRaisesRegex(RuntimeError, 'FENCE_SUBMISSION_NOT_OWNED'):
                gate.exchange(frame, self.command, 123.0)
            self.assertEqual(frame, bytearray(len(frame)))
            self.assertTrue(self.fence.pending())
        self.worker.assert_called_once()
        self.launcher.assert_not_called()

    def test_pending_blocks_launch_and_uncertain_worker_latches(self):
        with self.fence:
            self.fence.arm()
            backend, path, _api = self.backend('ibgateway.exe')
            with self.assertRaisesRegex(RuntimeError, 'LAUNCH_FENCE_PENDING'):
                backend.start(path)
            self.launcher.assert_not_called()
            # Окремий модельний RUN: pending належить цьому власнику fence.
            permission = RecoveryPermission()
            lease = permission.enable()
            gate = NativeDispatchGate(
                permission, lease, self.fence,
                launcher=self.launcher, exchange=self.worker,
            )

            def uncertain(frame, _factory, _deadline):
                wipe(frame)
                return 2

            self.worker.side_effect = uncertain
            frame = bytearray(b'fixture')
            with self.assertRaisesRegex(RuntimeError, 'NATIVE_SUBMISSION_UNCONFIRMED'):
                gate.exchange(frame, self.command, 123.0)
            self.assertEqual(frame, bytearray(len(frame)))
            self.assertTrue(self.fence.pending())
            permission.stop()
            self.assertIsNone(permission.enable())
        self.worker.assert_called_once()


if __name__ == '__main__':
    unittest.main()
