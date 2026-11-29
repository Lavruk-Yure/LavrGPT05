"""G02 TEST_ONLY regression: Windows inventory, recovery, passive listener evidence.

Native integration tests require Windows interactive session and use only
owned dummy processes and a local ephemeral listening socket, no IB API.
"""

import os
from pathlib import Path
import shutil
import socket
import struct
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from guardian.guardian_config import Intent, IntentStore, Profile
from guardian.guardian_core import Guardian, State
from guardian.g02_supervisor import Supervisor
from guardian.process_monitor import ProcessIdentity, current_session_id
from guardian.single_instance import InstanceLock
from guardian.windows_backend import WindowsAPI, WindowsBackend, parse_listeners


class FakeAPI:
    def __init__(self):
        self.items = []
        self.owners = set()
        self.fail = False

    def inventory(self, _names):
        if self.fail:
            raise OSError('unknown inventory')
        return list(self.items)

    def listener_pids(self, _port):
        if self.fail:
            raise OSError('unknown table')
        return self.owners


class FakeChild:
    def __init__(self, args):
        self.args = args
        self.dead = False

    def poll(self):
        return 0 if self.dead else None


class G02Tests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.exe = str(self.root / 'guardian_dummy.exe')
        Path(self.exe).touch()
        self.api = FakeAPI()
        self.session = 2
        self.children = []
        self.events = []
        self.now = 0
        self.backend = WindowsBackend(
            [self.exe], launch_paths=[self.exe], api=self.api,
            session_provider=lambda: self.session, launcher=self.launch,
        )
        self.profile = Profile('TEST', self.exe, enabled=True,
                               auto_start=True, auto_recover=True,
                               initial_intent=Intent.RUN, missing_grace=30)

    def launch(self, args, **kwargs):
        self.assertFalse(kwargs['shell'])
        self.assertEqual(kwargs['cwd'], str(self.root))
        child = FakeChild(args)
        self.children.append(child)
        return child

    def emit(self, event, name, **details):
        self.events.append((event, name, details))

    def guardian(self):
        profiles = {'TEST': self.profile}
        return Guardian(profiles, IntentStore(self.root / 'intent.json', profiles),
                        self.backend, 2, self.emit, lambda: self.now)

    def test_launch_disabled_by_default(self):
        b = WindowsBackend([self.exe], api=self.api,
                           session_provider=lambda: 2, launcher=self.launch)
        with self.assertRaises(PermissionError):
            b.start(self.exe)
        self.assertEqual(self.children, [])

    def test_session_zero_and_changed_session(self):
        with self.assertRaises(ValueError):
            WindowsBackend([self.exe], api=self.api, session_provider=lambda: 0)
        self.session = 3
        with self.assertRaises(RuntimeError):
            self.backend.start(self.exe)
        self.assertEqual(self.children, [])

    def test_fresh_inventory_blocks_duplicate_and_foreign(self):
        for session in (2, 3):
            self.api.items = [ProcessIdentity(88, self.exe, session)]
            with self.assertRaises(RuntimeError):
                self.backend.start(self.exe)
        other = str(self.root / 'other' / Path(self.exe).name)
        self.api.items = [ProcessIdentity(88, other, 3)]
        with self.assertRaises(RuntimeError):
            self.backend.start(self.exe)
        self.assertEqual(self.children, [])

    def test_incomplete_inventory_blocks_launch(self):
        self.api.fail = True
        with self.assertRaises(OSError):
            self.backend.start(self.exe)
        self.assertEqual(self.children, [])

    def test_launch_pending_process_blocks_duplicate(self):
        self.backend.start(self.exe)
        with self.assertRaises(RuntimeError):
            self.backend.start(self.exe)
        self.children[0].dead = True
        self.backend.start(self.exe)
        self.assertEqual(len(self.children), 2)

    def test_auto_restart_within_grace(self):
        g = self.guardian()
        self.api.items = [ProcessIdentity(11, self.exe, 2)]
        self.assertEqual(g.tick()['TEST'], State.RUNNING)
        self.now = 10
        self.api.items = []
        self.assertEqual(g.tick()['TEST'], State.MISSING_GRACE)
        self.now = 29
        self.api.items = [ProcessIdentity(12, self.exe, 2)]
        self.assertEqual(g.tick()['TEST'], State.RUNNING)
        self.assertEqual(self.children, [])
        self.assertEqual(g.runtime['TEST'].pid, 12)

    def test_missing_after_grace_restarts(self):
        g = self.guardian()
        self.api.items = [ProcessIdentity(11, self.exe, 2)]
        g.tick()
        self.api.items = []
        self.now = 1
        g.tick()
        self.now = 31
        self.assertEqual(g.tick()['TEST'], State.STARTING)
        self.assertEqual(len(self.children), 1)
        self.api.items = [ProcessIdentity(12, self.exe, 2)]
        self.now = 32
        self.assertEqual(g.tick()['TEST'], State.RUNNING)

    def test_port_ownership_never_restarts(self):
        g = self.guardian()
        s = Supervisor(g, self.backend, self.root / 'lock', self.emit, {'TEST': 4002})
        self.api.items = [ProcessIdentity(11, self.exe, 2)]
        for owners, status in [(set(), 'NOT_LISTENING'),
                               ({99}, 'LISTENER_CONFLICT'),
                               ({11}, 'LISTENING_OWNED'),
                               ({11, 99}, 'LISTENER_CONFLICT')]:
            self.api.owners = owners
            self.assertEqual(s.tick()['TEST'], State.RUNNING)
            self.assertEqual(s.readiness['TEST'], (status, 11))
        self.assertEqual(self.children, [])

    def test_port_query_failure_is_unknown(self):
        g = self.guardian()
        s = Supervisor(g, self.backend, self.root / 'lock', self.emit, {'TEST': 4002})
        self.api.items = [ProcessIdentity(11, self.exe, 2)]
        with patch.object(self.api, 'listener_pids', side_effect=OSError):
            self.assertEqual(s.tick()['TEST'], State.RUNNING)
        self.assertEqual(s.readiness['TEST'], ('UNKNOWN', 11))
        self.assertEqual(self.children, [])

    def test_tcp_layout_v4_v6_and_truncation(self):
        for family, stride, port_off, pid_off in [
            (socket.AF_INET, 24, 8, 20), (socket.AF_INET6, 56, 20, 52)
        ]:
            raw = bytearray(4 + 2 * stride)
            struct.pack_into('<I', raw, 0, 2)
            for i, port, pid in [(0, 4002, 123), (1, 7497, 456)]:
                struct.pack_into('!H', raw, 4 + i * stride + port_off, port)
                struct.pack_into('<I', raw, 4 + i * stride + pid_off, pid)
            self.assertEqual(parse_listeners(raw, family, 4002), {123})
            self.assertEqual(parse_listeners(raw, family, 7497), {456})
            with self.assertRaises(ValueError):
                parse_listeners(raw[:-1], family, 4002)

    def test_supervisor_lock_and_stop(self):
        s = Supervisor(self.guardian(), self.backend, self.root / 'lock', self.emit)
        stop = threading.Event()
        stop.set()
        with InstanceLock(self.root / 'lock'):
            with self.assertRaises(OSError):
                s.run(stop)
        s.run(stop)
        self.assertEqual(self.children, [])


@unittest.skipUnless(os.name == 'nt', 'Native Windows acceptance required')
class NativeG02Tests(unittest.TestCase):
    def test_native_listener_owner(self):
        api = WindowsAPI()
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(('127.0.0.1', 0))
            sock.listen()
            self.assertIn(os.getpid(), api.listener_pids(sock.getsockname()[1]))

    def test_native_dummy_identity_and_recovery(self):
        session = current_session_id()
        self.assertGreater(session, 0, 'Run in an interactive session')
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            # The venv launcher is not the executable to copy for this test.
            base = Path(
                getattr(sys, '_base_executable', sys.executable)
            ).resolve()
            exe = root / 'lavr_g02_dummy.exe'
            shutil.copy2(base, exe)
            for pattern in ('python*.dll', 'vcruntime*.dll'):
                for dll in base.parent.glob(pattern):
                    shutil.copy2(dll, root / dll.name)
            backend = WindowsBackend(
                [str(exe)], launch_paths=[str(exe)],
                arguments={str(exe): ('-S', '-c', 'import time; time.sleep(90)')},
            )
            profile = Profile('TEST', str(exe), enabled=True, auto_start=True,
                              auto_recover=True, initial_intent=Intent.RUN,
                              missing_grace=1, startup_grace=5, retry_base=1)
            profiles = {'TEST': profile}
            now = [0]
            g = Guardian(profiles, IntentStore(root / 'intent.json', profiles),
                         backend, session, lambda *a, **kw: None, lambda: now[0])

            def observe():
                for _ in range(50):
                    if g.tick()['TEST'] == State.RUNNING:
                        return g.runtime['TEST'].pid
                    time.sleep(0.1)
                self.fail('Dummy was not observed')

            children = []
            try:
                with patch.dict(os.environ, {'PYTHONHOME': sys.base_prefix}):
                    g.tick()
                    now[0] = 1
                    self.assertEqual(g.tick()['TEST'], State.STARTING)
                    children.append(backend.children[-1])
                    pid = observe()
                    self.assertEqual(pid, children[-1].pid)
                    self.assertIsNone(children[-1].poll())
                    children[-1].terminate()
                    children[-1].wait(timeout=10)
                    now[0] = 2
                    self.assertEqual(g.tick()['TEST'], State.MISSING_GRACE)
                    now[0] = 3
                    self.assertEqual(g.tick()['TEST'], State.STARTING)
                    children.append(backend.children[-1])
                    self.assertNotEqual(observe(), pid)
                    self.assertIsNone(children[-1].poll())
                    g.set_intent('TEST', Intent.STOP)
                    children[-1].terminate()
                    children[-1].wait(timeout=10)
                    now[0] = 100
                    self.assertEqual(g.tick()['TEST'], State.STOP_INTENT)
                    self.assertEqual(len(children), 2)
            finally:
                for child in children + backend.children:
                    if child.poll() is None:
                        child.terminate()
                    child.wait(timeout=10)


if __name__ == '__main__':
    suite = unittest.defaultTestLoader.loadTestsFromModule(sys.modules[__name__])
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    print('broker_requests=0')
    print('broker_execution_attempted=False')
    print('real_application_launches=0')
    if not result.wasSuccessful():
        print('G02 RED')
    elif result.skipped:
        print('G02 WINDOWS_PENDING')
    else:
        print('G02 GREEN')
    sys.exit(0 if result.wasSuccessful() and not result.skipped else 1)
