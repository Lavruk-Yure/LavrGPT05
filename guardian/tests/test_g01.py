"""test_g01.py — G01 TEST_ONLY regression.

Сценарії: конфіг -> intent -> inventory -> рішення -> dummy start -> журнал.
Віртуальний час для deterministic tests; справжній дочірній Python лише
для smoke. Не звертається до брокерів, не запускає реальні EXE LGE/IB/TWS,
не змінює Windows scheduler; фінальний marker лише після всіх assertions.
"""

from dataclasses import replace
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from guardian.guardian_config import Intent, IntentStore, Profile, load_profiles
from guardian.guardian_core import Guardian, State
from guardian.guardian_log import Journal
from guardian.process_monitor import ProcessIdentity, current_session_id
from guardian.single_instance import InstanceLock


class FakeBackend:
    """Детермінований inventory і реєстратор запитів запуску."""

    def __init__(self):
        self.processes = []
        self.starts = []
        self.fail_inventory = False
        self.fail_start = False

    def snapshot(self):
        if self.fail_inventory:
            raise OSError("inventory unavailable")
        return list(self.processes)

    def start(self, executable):
        self.starts.append(executable)
        if self.fail_start:
            raise OSError("launch failed")


class DummyBackend:
    """Запускає лише фіксований Python sleep, спостерігає власних дітей."""

    def __init__(self):
        self.children = []
        self.session_id = current_session_id()
        self.executable = sys.executable

    def snapshot(self):
        return [
            ProcessIdentity(p.pid, self.executable, self.session_id)
            for p in self.children if p.poll() is None
        ]

    def start(self, executable):
        if executable != self.executable:
            raise ValueError("Dummy only")
        self.children.append(subprocess.Popen([
            sys.executable, "-c", "import time; time.sleep(90)",
        ], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL))

    def close(self):
        for p in self.children:
            if p.poll() is None:
                p.terminate()
            p.wait(timeout=10)


class G01Tests(unittest.TestCase):
    """Контракт ядра, межі запуску, persistence та process smoke."""

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name)
        self.now = 0
        self.backend = FakeBackend()
        self.profile = Profile(
            "TEST", r"C:\dummy\test.exe", enabled=True, auto_start=True,
            auto_recover=True, initial_intent=Intent.RUN, missing_grace=2,
            startup_grace=3, retry_base=4, retry_cap=8, max_attempts=3,
            stable_seconds=10,
        )

    def make(self, profile=None, backend=None, session=2):
        p = profile or self.profile
        profiles = {p.name: p}
        store = IntentStore(self.path / "intent.json", profiles)
        return Guardian(profiles, store, backend or self.backend, session,
                        Journal(self.path / "events.jsonl"), lambda: self.now)

    def tick(self, g, now):
        self.now = now
        return g.tick()["TEST"]

    def test_config_all_real_profiles_disabled(self):
        profiles = load_profiles(Path(__file__).parents[1] / "guardian.example.json")
        self.assertEqual(set(profiles), {"IB_GATEWAY", "TWS", "LGE"})
        self.assertTrue(all(not p.enabled for p in profiles.values()))
        g = Guardian(profiles, IntentStore(self.path / "intent.json", profiles),
                     self.backend, 2, Journal(self.path / "events.jsonl"),
                     lambda: self.now)
        self.assertEqual(set(g.tick().values()), {State.DISABLED})
        self.assertEqual(self.backend.starts, [])
        self.assertFalse(profiles["TWS"].auto_start)
        self.assertFalse(profiles["TWS"].auto_recover)

    def test_identity_conflict_and_case(self):
        g = self.make()
        self.backend.processes = [ProcessIdentity(10, r"C:\other\test.exe", 2),
                                  ProcessIdentity(11, r"c:\DUMMY\TEST.exe", 2)]
        self.assertEqual(self.tick(g, 0), State.RUNNING)
        self.assertEqual(g.runtime["TEST"].pid, 11)
        self.backend.processes.append(ProcessIdentity(12, self.profile.executable, 3))
        self.assertEqual(self.tick(g, 100), State.CONFLICT)
        self.backend.processes = [ProcessIdentity(12, self.profile.executable, 3)]
        self.assertEqual(self.tick(g, 200), State.CONFLICT)
        self.backend.processes = [ProcessIdentity(13, self.profile.executable, 2),
                                  ProcessIdentity(14, self.profile.executable, 2)]
        self.assertEqual(self.tick(g, 300), State.CONFLICT)
        self.assertEqual(self.backend.starts, [])

    def test_start_and_recover_with_grace(self):
        g = self.make()
        self.assertEqual(self.tick(g, 0), State.MISSING_GRACE)
        self.assertEqual(self.tick(g, 2), State.STARTING)
        self.assertEqual(self.tick(g, 3), State.STARTING)
        self.backend.processes = [ProcessIdentity(21, self.profile.executable, 2)]
        self.assertEqual(self.tick(g, 4), State.RUNNING)
        self.backend.processes = []
        self.assertEqual(self.tick(g, 15), State.MISSING_GRACE)
        self.backend.processes = [ProcessIdentity(22, self.profile.executable, 2)]
        self.assertEqual(self.tick(g, 16), State.RUNNING)
        self.assertEqual(len(self.backend.starts), 1)  # native restart
        self.backend.processes = []
        self.assertEqual(self.tick(g, 27), State.MISSING_GRACE)
        self.assertEqual(self.tick(g, 29), State.STARTING)
        self.assertEqual(len(self.backend.starts), 2)

    def test_backoff_exhaustion_and_explicit_reset(self):
        g = self.make()
        self.backend.fail_start = True
        for t in (0, 2, 3, 5, 6, 10, 13, 14, 1000):
            self.tick(g, t)
        self.assertEqual(len(self.backend.starts), 3)
        self.assertEqual(g.runtime["TEST"].state, State.EXHAUSTED)
        g.set_intent("TEST", Intent.RUN)
        self.tick(g, 1001)
        self.tick(g, 1003)
        self.assertEqual(len(self.backend.starts), 4)

    def test_stable_run_resets_attempts(self):
        g = self.make()
        self.tick(g, 0)
        self.tick(g, 2)
        self.backend.processes = [ProcessIdentity(33, self.profile.executable, 2)]
        self.tick(g, 3)
        self.assertEqual(g.runtime["TEST"].attempts, 1)
        self.tick(g, 13)
        self.assertEqual(g.runtime["TEST"].attempts, 0)

    def test_stop_persists_and_never_starts(self):
        g = self.make()
        g.set_intent("TEST", Intent.STOP)
        self.assertEqual(self.tick(g, 1000), State.STOP_INTENT)
        g2 = self.make()
        self.assertEqual(g2.intents["TEST"], Intent.STOP)
        self.assertEqual(self.tick(g2, 2000), State.STOP_INTENT)
        self.assertEqual(self.backend.starts, [])
        g2.set_intent("TEST", Intent.RUN)
        self.tick(g2, 2001)
        self.tick(g2, 2003)
        self.assertEqual(len(self.backend.starts), 1)

    def test_manual_tws_no_auto_restart(self):
        g = self.make(replace(self.profile, auto_start=False, auto_recover=False,
                              initial_intent=Intent.STOP))
        self.assertEqual(self.tick(g, 0), State.STOP_INTENT)
        g.set_intent("TEST", Intent.RUN)
        self.tick(g, 1)
        self.tick(g, 3)
        self.backend.processes = [ProcessIdentity(30, self.profile.executable, 2)]
        self.assertEqual(self.tick(g, 4), State.RUNNING)
        self.backend.processes = []
        self.assertEqual(self.tick(g, 100), State.MANUAL_WAIT)
        self.assertEqual(len(self.backend.starts), 1)
        g2 = self.make(replace(self.profile, auto_start=False, auto_recover=False))
        self.assertEqual(self.tick(g2, 200), State.MANUAL_WAIT)

    def test_inventory_failure_blocks_launch(self):
        g = self.make()
        self.tick(g, 0)
        self.backend.fail_inventory = True
        self.assertEqual(self.tick(g, 100), State.UNKNOWN)
        self.backend.fail_inventory = False
        self.assertEqual(self.tick(g, 101), State.MISSING_GRACE)
        self.assertEqual(self.backend.starts, [])

    def test_corrupt_intent_fails_closed(self):
        (self.path / "intent.json").write_text("{", encoding="utf-8")
        with self.assertRaises(ValueError):
            self.make()
        self.assertEqual(self.backend.starts, [])

    def test_session_zero_rejected(self):
        with self.assertRaises(ValueError):
            self.make(session=0)

    def test_lock_single_owner(self):
        path = self.path / "guardian.lock"
        with InstanceLock(path):
            with self.assertRaises(OSError):
                with InstanceLock(path):
                    self.fail("Second owner")
        with InstanceLock(path):
            self.assertTrue(path.exists())

    def test_structured_events(self):
        g = self.make()
        self.tick(g, 0)
        self.tick(g, 2)
        self.backend.processes = [ProcessIdentity(44, self.profile.executable, 2)]
        self.tick(g, 3)
        self.backend.processes = []
        self.tick(g, 4)
        entries = [json.loads(line) for line in
                   (self.path / "events.jsonl").read_text().splitlines()]
        events = [entry["event"] for entry in entries]
        self.assertIn("START_REQUEST", events)
        self.assertIn("PROCESS_OBSERVED", events)
        self.assertIn("PROCESS_LOST", events)
        self.assertTrue(all("utc" in entry and "profile" in entry for entry in entries))

    def test_real_dummy_process_recovery(self):
        b = DummyBackend()
        self.addCleanup(b.close)
        g = self.make(replace(self.profile, executable=sys.executable), b, b.session_id)
        self.tick(g, 0)
        self.assertEqual(self.tick(g, 2), State.STARTING)
        self.assertEqual(self.tick(g, 3), State.RUNNING)
        pid = b.children[0].pid
        b.children[0].terminate()
        b.children[0].wait(timeout=10)
        self.assertEqual(self.tick(g, 4), State.MISSING_GRACE)
        self.assertEqual(self.tick(g, 6), State.STARTING)
        self.assertEqual(self.tick(g, 7), State.RUNNING)
        self.assertNotEqual(b.children[1].pid, pid)
        g.set_intent("TEST", Intent.STOP)
        b.children[1].terminate()
        b.children[1].wait(timeout=10)
        self.assertEqual(self.tick(g, 100), State.STOP_INTENT)
        self.assertEqual(len(b.children), 2)


if __name__ == "__main__":
    result = unittest.TextTestRunner(verbosity=2).run(
        unittest.defaultTestLoader.loadTestsFromTestCase(G01Tests)
    )
    print("broker_requests=0")
    print("broker_execution_attempted=False")
    print("real_application_launches=0")
    print("G01 GREEN" if result.wasSuccessful() else "G01 RED")
    sys.exit(0 if result.wasSuccessful() else 1)
