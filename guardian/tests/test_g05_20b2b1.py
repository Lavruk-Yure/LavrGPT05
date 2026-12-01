"""Перевірка ABI та життєвого циклу приватного Windows job."""
import ctypes as c
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from guardian.worker_job import (
    BasicLimits, DummyJobWorker, ExtendedLimits, JobAPI, ProcessInfo,
    StartupInfo, StartupInfoEx, dummy_command, WAIT_OBJECT_0,
)


class JobModelTests(unittest.TestCase):
    def test_x64_layout(self):
        self.assertEqual(c.sizeof(c.c_void_p), 8)
        self.assertEqual(c.sizeof(BasicLimits), 64)
        self.assertEqual(c.sizeof(ExtendedLimits), 144)
        self.assertEqual(c.sizeof(StartupInfo), 104)
        self.assertEqual(c.sizeof(StartupInfoEx), 112)
        self.assertEqual(c.sizeof(ProcessInfo), 24)
        self.assertEqual(BasicLimits.LimitFlags.offset, 16)

    def test_dummy_command(self):
        command = dummy_command(1)
        self.assertTrue(Path(command[0]).is_absolute())
        self.assertEqual(command[1:], ["-I", "-c", "import time; time.sleep(1)"])
        for value in (-1, 121, True):
            with self.subTest(value=value), self.assertRaises(ValueError):
                dummy_command(value)


@unittest.skipUnless(os.name == "nt", "Native Windows")
class NativeJobTests(unittest.TestCase):
    def test_normal_exit(self):
        with DummyJobWorker(0) as worker:
            self.assertTrue(worker.wait(5000))

    def test_close_kills_only_dummy(self):
        with DummyJobWorker() as worker:
            api = worker.api
            handle = api.open_process(0x00100000, False, worker.pid)
            self.assertTrue(handle)
            try:
                self.assertFalse(worker.wait(50))
                worker.close()
                self.assertEqual(api.wait(handle, 5000), WAIT_OBJECT_0)
            finally:
                api.close(handle)

    def test_abrupt_owner_death(self):
        api = JobAPI()
        with tempfile.TemporaryDirectory() as directory:
            signal = Path(directory) / "worker.pid"
            code = (
                "import sys,time; from pathlib import Path; "
                "from guardian.worker_job import DummyJobWorker; "
                "w=DummyJobWorker(); p=Path(sys.argv[1]); "
                "p.with_suffix('.tmp').write_text(str(w.pid)); "
                "p.with_suffix('.tmp').replace(p); time.sleep(120)"
            )
            executable = getattr(sys, "_base_executable", None) or sys.executable
            owner = subprocess.Popen([executable, "-c", code, str(signal)])
            handle = None
            try:
                deadline = time.monotonic() + 15
                while not signal.exists() and time.monotonic() < deadline:
                    if owner.poll() is not None:
                        self.fail("DUMMY_OWNER_EXITED")
                    time.sleep(0.05)
                self.assertTrue(signal.exists())
                pid = int(signal.read_text(encoding="ascii"))
                handle = api.open_process(0x00100000, False, pid)
                self.assertTrue(handle)
                self.assertEqual(api.wait(handle, 0), 258)
                owner.kill()
                owner.wait(timeout=5)
                self.assertEqual(api.wait(handle, 5000), WAIT_OBJECT_0)
            finally:
                if owner.poll() is None:
                    owner.kill()
                    owner.wait(timeout=5)
                if handle:
                    api.close(handle)


if __name__ == "__main__":
    unittest.main()
