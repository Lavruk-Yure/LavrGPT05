"""G07-05B-05H-03. No native processes or UI."""

import os
import unittest
from dataclasses import replace

from guardian.lge_monitor_test_only import LgeMonitor, State
from guardian.process_identity import NativeIdentity
from guardian.windows_backend import WindowsBackend

PATH = r"C:\Lab\LGE.exe"


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.session = 1
        self.parent = NativeIdentity(101, PATH, 1, 100, b"user")
        self.child = replace(self.parent, pid=102, created=101)
        self.rows = [self.child, self.parent]
        self.links = {101: 50, 102: 101}
        self.backend = WindowsBackend(
            [PATH],
            api=self,
            session_provider=lambda: self.session,
            launcher=lambda *a, **kw: self.fail("launch"),
        )
        self.monitor = LgeMonitor(
            PATH,
            backend=self.backend,
            api=self,
            clock=lambda: self.now,
            command_reader=lambda _pid: "",
        )

    def inventory(self, names):
        self.assertIn("lge.exe", names)
        return self.rows

    def parent_pids(self):
        return self.links

    def read(self, pid):
        if pid == os.getpid():
            return replace(self.parent, pid=pid, executable=r"C:\python.exe")
        for row in self.rows:
            if row.pid == pid:
                return row
        raise PermissionError()

    def check(self, state):
        result = self.monitor.poll()
        self.assertEqual(result.state, state)
        return result

    def test_start(self):
        self.rows = []
        self.check(State.ABSENT)
        self.rows.append(self.parent)
        self.check(State.STARTING)
        self.rows.append(self.child)
        result = self.check(State.PROCESS_READY)
        self.assertEqual(result.members, ((101, 100), (102, 101)))
        self.assertFalse(self.backend.allowed)

    def test_partial_timeout(self):
        self.rows = [self.parent]
        self.check(State.STARTING)
        self.now = 29.99
        self.check(State.STARTING)
        self.now = 30
        self.check(State.DEGRADED)

    def test_loss(self):
        self.check(State.PROCESS_READY)
        self.rows = [self.child]
        self.check(State.DEGRADED)
        self.rows = []
        self.check(State.RESTART_WAIT)
        self.now = 9.99
        self.check(State.RESTART_WAIT)
        self.now = 10
        self.check(State.LOST)

    def test_replacement_after_gap(self):
        self.check(State.PROCESS_READY)
        self.rows = []
        self.check(State.RESTART_WAIT)
        self.rows = [
            replace(self.parent, pid=103, created=200),
            replace(self.child, pid=104, created=201),
        ]
        self.links = {103: 101, 104: 103}
        self.assertTrue(self.check(State.PROCESS_READY).replacement)
        self.assertFalse(self.check(State.PROCESS_READY).replacement)

    def test_reused_pid(self):
        self.check(State.PROCESS_READY)
        self.rows[0] = replace(self.child, created=120)
        self.assertTrue(self.check(State.PROCESS_READY).replacement)

    def test_overlap_and_duplicate(self):
        self.rows.append(replace(self.child, pid=103))
        self.check(State.CONFLICT)
        self.rows = [self.child, self.child]
        self.check(State.CONFLICT)

    def test_identity(self):
        for changes in (
            dict(sid=b"other"),
            dict(session_id=2),
            dict(executable=r"D:\LGE.exe"),
            dict(created=99),
        ):
            with self.subTest(changes=changes):
                self.rows[0] = replace(self.child, **changes)
                self.check(State.CONFLICT)

    def test_invalid_links(self):
        self.links[102] = 50
        self.check(State.CONFLICT)

    def test_broker_ignored(self):
        self.rows.append(replace(self.child, pid=103, executable=r"C:\tws.exe"))
        self.check(State.PROCESS_READY)

    def test_access_error_breaks_absence(self):
        self.check(State.PROCESS_READY)
        self.rows = []
        self.check(State.RESTART_WAIT)
        self.now = 9
        self.backend.snapshot = lambda: self.read(-1)
        self.check(State.UNKNOWN)
        del self.backend.snapshot
        self.now = 11
        self.check(State.RESTART_WAIT)

    def test_session_change(self):
        self.session = 2
        self.check(State.UNKNOWN)

    def test_race(self):
        snapshots = iter([[], self.rows])
        self.backend.snapshot = lambda: next(snapshots)
        self.check(State.UNKNOWN)

    def test_unmonitored_path(self):
        with self.assertRaises(ValueError):
            LgeMonitor(r"D:\LGE.exe", backend=self.backend, api=self)

    def test_extra_process_is_diagnostic_only(self):
        self.check(State.PROCESS_READY)
        self.rows.append(replace(self.child, pid=103, created=110))
        self.links[103] = 102
        result = self.check(State.CONFLICT)
        self.assertEqual(result.reason, "EXTRA_LGE_PROCESSES")
        self.assertEqual(result.pid_ppid, ((101, 50), (102, 101), (103, 102)))
        self.rows.pop()
        self.assertFalse(self.check(State.PROCESS_READY).replacement)

    def test_missing_diagnostic_links(self):
        self.rows.append(replace(self.child, pid=103))
        self.links = {}
        result = self.check(State.CONFLICT)
        self.assertEqual(result.pid_ppid[-1], (103, None))

    def test_external_error_not_logged(self):
        def failed_snapshot():
            raise RuntimeError("sensitive information")

        self.backend.snapshot = failed_snapshot
        result = self.check(State.CONFLICT)
        self.assertEqual(result.reason, "CHECK_FAILED")
        self.assertNotIn("sensitive", repr(result))

    def add_probe(self):
        self.check(State.PROCESS_READY)
        self.rows.append(replace(self.child, pid=103, created=110))
        self.links[103] = 102
        self.command = PATH + " -m core.ctrader_account_list_probe_runner"
        self.monitor.command_reader = self.read_command

    def read_command(self, pid):
        self.assertEqual(pid, 103)
        return self.command

    def test_sequential_probes(self):
        self.add_probe()
        for kind in ("list", "snapshot"):
            self.command = f'"{PATH}" -m core.ctrader_account_{kind}_probe_runner'
            result = self.check(State.AUXILIARY_ACTIVE)
            self.assertEqual(result.reason, "CTRADER_" + kind.upper())
            self.assertEqual(result.members, ((101, 100), (102, 101)))
            self.assertFalse(result.replacement)
            self.rows[-1] = replace(self.rows[-1], created=111)
        self.rows.pop()
        self.assertFalse(self.check(State.PROCESS_READY).replacement)

    def test_unknown_command(self):
        self.add_probe()
        original = self.command
        for cmd in (
            original + " private",
            original.replace("list", "other"),
            original.replace("Lab", "Elsewhere"),
            PATH,
        ):
            self.command = cmd
            self.assertNotIn("private", repr(self.check(State.CONFLICT)))

    def test_no_baseline(self):
        self.add_probe()
        other = LgeMonitor(
            PATH,
            backend=self.backend,
            api=self,
            command_reader=self.read_command,
        )
        self.assertEqual(other.poll().state, State.CONFLICT)

    def test_unrelated_extra(self):
        self.add_probe()
        self.links[103] = 101
        self.check(State.CONFLICT)

    def test_probe_access_denied(self):
        self.add_probe()
        self.monitor.command_reader = lambda pid: self.read(-pid)
        self.check(State.CONFLICT)

    def test_probe_identity(self):
        self.add_probe()
        for changes in (dict(created=101), dict(sid=b"other"), dict(session_id=2)):
            self.rows[-1] = replace(self.child, pid=103, **changes)
            self.check(State.CONFLICT)

    def test_multiple_helpers(self):
        self.add_probe()
        self.rows.append(replace(self.child, pid=104, created=112))
        self.links[104] = 102
        self.check(State.CONFLICT)

    def test_parent_lost_during_probe(self):
        self.add_probe()
        self.check(State.AUXILIARY_ACTIVE)
        self.rows.remove(self.parent)
        self.check(State.CONFLICT)

    def test_pair_changed_under_probe(self):
        self.add_probe()
        self.rows[0] = replace(self.child, created=102)
        self.check(State.CONFLICT)

    def test_link_changed_during_query(self):
        self.add_probe()

        def change(pid):
            self.links[pid] = 50
            return self.command

        self.monitor.command_reader = change
        self.check(State.CONFLICT)
