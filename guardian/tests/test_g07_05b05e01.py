"""G07-05B-05E-01 TEST_ONLY: автоматичний пасивний Refresh."""

import importlib.util
import os
import tempfile
import unittest
from pathlib import Path
from threading import Event, get_ident

from guardian.auth_state_machine import AuthState
from guardian.guardian_core import State
from guardian.gui_status_refresh import GuiStatusRefresh, StatusRows
from guardian.recovery_cycle import CycleResult
from guardian.recovery_native_session import GATEWAY
from guardian.tests.test_g07_05b04 import (
    PATHS,
    credentials,
    make_recovery_factory,
    until,
)


def rows(pid: int | None) -> StatusRows:
    gateway = (
        (GATEWAY, "ABSENT", None, None)
        if pid is None
        else (
            GATEWAY,
            "PRESENT",
            pid,
            "LISTENING_OWNED",
        )
    )
    return [gateway, ("TWS", "ABSENT", None, None), ("LGE", "PRESENT", 900, None)]


def until_snapshot(refresh, expected):
    received = []

    def advance():
        snapshot = refresh.advance()
        if snapshot is not None:
            received.append(snapshot)

    return until(lambda: expected in received, advance)


class StatusRefreshTests(unittest.TestCase):
    def test_initial_periodic_and_manual_refresh_off_gui_thread(self):
        now = [0.0]
        pid = [100]
        owner = get_ident()
        calls = []

        def backend_factory(paths):
            return tuple(paths)

        def observer(backend, paths, port):
            calls.append((get_ident(), backend, dict(paths), port))
            return rows(pid[0])

        refresh = GuiStatusRefresh(
            backend_factory,
            observer,
            PATHS,
            4002,
            clock=lambda: now[0],
        )
        try:
            refresh.request()
            self.assertTrue(until_snapshot(refresh, (rows(100), None)))
            self.assertEqual(len(calls), 1)
            pid[0] = 200
            now[0] = 1.0
            self.assertIsNone(refresh.advance())
            self.assertEqual(len(calls), 1)
            now[0] = 2.0
            self.assertTrue(until_snapshot(refresh, (rows(200), None)))
            pid[0] = 300
            refresh.request()
            self.assertTrue(until_snapshot(refresh, (rows(300), None)))
            self.assertEqual(len(calls), 3)
            for thread, executables, observed_paths, observed_port in calls:
                self.assertNotEqual(thread, owner)
                self.assertEqual(executables, tuple(PATHS.values()))
                self.assertEqual(observed_paths, PATHS)
                self.assertEqual(observed_port, 4002)
        finally:
            self.assertTrue(until(refresh.close, lambda: None))

    def test_inflight_requests_coalesce_and_old_pid_is_discarded(self):
        entered, release = Event(), Event()
        calls = []

        def observer(_backend, _paths, _port):
            calls.append(1)
            if len(calls) == 1:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("FIXTURE_TIMEOUT")
                return rows(100)
            return rows(200)

        refresh = GuiStatusRefresh(
            lambda _paths: None,
            observer,
            PATHS,
            4002,
            clock=lambda: 0.0,
        )
        seen = []

        def advance():
            snapshot = refresh.advance()
            if snapshot is not None:
                seen.append(snapshot)

        try:
            refresh.request()
            refresh.advance()
            self.assertTrue(entered.wait(5))
            for _ in range(10):
                refresh.request()
                self.assertIsNone(refresh.advance())
            self.assertEqual(len(calls), 1)
            release.set()
            self.assertTrue(until(lambda: bool(seen), advance))
            self.assertEqual(seen, [(rows(200), None)])
            self.assertEqual(len(calls), 2)
        finally:
            release.set()
            self.assertTrue(until(refresh.close, lambda: None))

    def test_observation_error_removes_old_pid_and_next_refresh_recovers(self):
        fail = Event()

        def observer(_backend, _paths, _port):
            if fail.is_set():
                raise PermissionError("fixture private message")
            return rows(100)

        refresh = GuiStatusRefresh(
            lambda _paths: None,
            observer,
            PATHS,
            4002,
            clock=lambda: 0.0,
        )
        try:
            self.assertTrue(until_snapshot(refresh, (rows(100), None)))
            fail.set()
            refresh.request()
            self.assertTrue(until_snapshot(refresh, (None, "PermissionError")))
            fail.clear()
            refresh.request()
            self.assertTrue(until_snapshot(refresh, (rows(100), None)))
        finally:
            self.assertTrue(until(refresh.close, lambda: None))

    def test_exit_drains_without_queuing_another_snapshot(self):
        entered, release = Event(), Event()
        calls = []

        def observer(_backend, _paths, _port):
            calls.append(1)
            entered.set()
            if not release.wait(5):
                raise RuntimeError("FIXTURE_TIMEOUT")
            return rows(100)

        refresh = GuiStatusRefresh(
            lambda _paths: None,
            observer,
            PATHS,
            4002,
            clock=lambda: 0.0,
        )
        try:
            refresh.advance()
            self.assertTrue(entered.wait(5))
            refresh.request()
            self.assertFalse(refresh.close())
            self.assertIsNone(refresh.advance())
            release.set()
            self.assertTrue(until(refresh.close, lambda: None))
            refresh.request()
            self.assertIsNone(refresh.advance())
            self.assertEqual(calls, [1])
        finally:
            release.set()
            self.assertTrue(until(refresh.close, lambda: None))


@unittest.skipUnless(importlib.util.find_spec("PySide6"), "PySide6 required")
class StatusRefreshWindowTests(unittest.TestCase):
    def test_ready_restart_and_hidden_window_refresh_without_click(self):
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        from PySide6.QtWidgets import QApplication

        from guardian.guardian_gui import GuardianWindow

        app = QApplication.instance() or QApplication([])
        restart, restored = Event(), Event()
        pid: list[int | None] = [None]

        @make_recovery_factory
        def factory(_profile, _paths, _store, _permission, _lease):
            def tick():
                if restart.is_set() and not restored.is_set():
                    pid[0] = None
                    return CycleResult(State.MISSING_GRACE, AuthState.STARTING)
                pid[0] = 200 if restored.is_set() else 100
                return CycleResult(State.RUNNING, AuthState.READY)

            yield tick

        with tempfile.TemporaryDirectory() as tmp:
            window = GuardianWindow(
                PATHS,
                "TEST_ONLY",
                4002,
                lambda _paths: None,
                lambda *_args: rows(pid[0]),
                Path(tmp) / "fixture.conf",
                test_recovery_factory=factory,
                native_test_profile=GATEWAY,
            )
            recovery = window.recovery
            if recovery is None:
                raise AssertionError("RECOVERY_REQUIRED")

            def cell_text(row, column):
                item = window.table.item(row, column)
                if item is None:
                    raise AssertionError("TABLE_CELL_REQUIRED")
                return item.text()

            def row_is(process, expected_pid, listener, auth):
                return [cell_text(0, column) for column in (2, 3, 4, 7)] == [
                    process,
                    expected_pid,
                    listener,
                    auth,
                ]

            try:
                window.show()
                self.assertTrue(
                    until(
                        lambda: row_is("ABSENT", "—", "—", "STOP"),
                        app.processEvents,
                        seconds=10,
                    )
                )
                window.table.selectRow(0)
                credentials(window.session, GATEWAY)
                window.update_view()
                window.run_button.click()
                self.assertTrue(
                    until(
                        lambda: row_is(
                            "PRESENT", "100", "LISTENING_OWNED", "RUNNING / READY"
                        ),
                        app.processEvents,
                        seconds=10,
                    )
                )
                window.hide()
                restart.set()
                self.assertTrue(
                    until(
                        lambda: row_is("ABSENT", "—", "—", "MISSING_GRACE / STARTING"),
                        app.processEvents,
                        seconds=10,
                    )
                )
                restored.set()
                self.assertTrue(
                    until(
                        lambda: row_is(
                            "PRESENT", "200", "LISTENING_OWNED", "RUNNING / READY"
                        ),
                        app.processEvents,
                        seconds=10,
                    )
                )
                self.assertEqual(cell_text(2, 3), "900")
                self.assertEqual(window.table.currentRow(), 0)
                window.request_stop()
                self.assertTrue(
                    until(lambda: recovery.can_run, app.processEvents, seconds=10)
                )
                self.assertFalse(window.session.has_credentials(GATEWAY))
            finally:
                window.exit_guardian()
                self.assertTrue(
                    until(
                        lambda: not window.recovery_timer.isActive(),
                        app.processEvents,
                        seconds=10,
                    )
                )
                window.deleteLater()
                app.processEvents()


if __name__ == "__main__":
    unittest.main()
