"""T116-58 TEST_ONLY — production GUI Market Data Only без брокерської мережі.

Підтверджує розділення штатного START і read-only DEMO шляху.
Production Controller/Area/Runtime-методи виконуються з поточного AST;
реальний Qt WSP перевіряється на LAVRUK, без Session/SDK/TCP.
"""

from __future__ import annotations

import ast
import copy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable
from unittest.mock import patch

import pytest

from tests.roadmap116.run_t116_56_market_data_only_runtime_start import (
    ACCOUNT_ID,
    RUNNING,
    STARTING,
    STOPPED,
    WORKSPACE_ID,
    MarketDataProvider,
    make_runtime,
    production_methods,
)
from tests.roadmap116.run_t116_57_market_data_only_gui_action_contract import (
    method_source,
)

ROOT = Path(__file__).resolve().parents[2]
AREA_PATH = ROOT / "core" / "algorithm_workspace_area.py"
CONTROLLER_PATH = ROOT / "core" / "algorithm_workspace_controller.py"

CONTROLLER_METHODS = (
    "begin_workspace_market_data_only_start",
    "complete_workspace_market_data_only_start",
    "advance_workspace_broker_market",
    "sync_attached_broker_risk_account_snapshots",
    "begin_workspace_runtime_stop",
    "complete_workspace_runtime_stop",
)


def production_controller_methods() -> dict[str, Callable[..., Any]]:
    """Завантажити фактичні методи Controller без Session та broker SDK."""
    tree = ast.parse(CONTROLLER_PATH.read_text(encoding="utf-8-sig"))
    klass = next(
        item
        for item in tree.body
        if isinstance(item, ast.ClassDef)
        and item.name == "AlgorithmWorkspaceController"
    )
    methods = {
        node.name: node for node in klass.body if isinstance(node, ast.FunctionDef)
    }
    assert set(CONTROLLER_METHODS) <= methods.keys()
    module = ast.Module(
        body=[
            ast.ImportFrom(
                module="__future__",
                names=[ast.alias(name="annotations")],
                level=0,
            ),
            *(copy.deepcopy(methods[name]) for name in CONTROLLER_METHODS),
        ],
        type_ignores=[],
    )
    ast.fix_missing_locations(module)
    scope: dict[str, Any] = {
        "WorkspaceRuntimeError": RuntimeError,
        "WORKSPACE_DATA_MODE_BROKER": "BROKER",
    }
    exec(compile(module, str(CONTROLLER_PATH), "exec"), scope)
    return {name: scope[name] for name in CONTROLLER_METHODS}


def make_controller(runtime: Any, workspace: Any) -> Any:
    """Фактичні Controller-методи поверх ізольованих об'єктів."""

    class ControllerProbe:
        def __init__(self) -> None:
            self.repository = SimpleNamespace(load_workspace=lambda _uid: workspace)
            self._runtimes = {runtime.context.workspace_uid: runtime}
            self.risk_sync_count = 0

        def ensure_workspace_runtime(self, workspace_uid: str) -> Any:
            assert workspace_uid in self._runtimes
            return self._runtimes[workspace_uid]

        def sync_workspace_risk_account_snapshot(self, _uid: str) -> None:
            self.risk_sync_count += 1
            raise AssertionError("risk snapshot must not be called in data-only")

    for name, method in production_controller_methods().items():
        setattr(ControllerProbe, name, method)
    return ControllerProbe()


def test_t116_58_production_source_and_controller_offline() -> None:
    """Перевірити роздільні GUI-маршрути й Controller без Qt/TCP."""
    window_click = method_source(
        AREA_PATH, "AlgorithmWorkspaceWindow", "_on_start_stop_clicked"
    )
    data_guard = method_source(
        AREA_PATH, "AlgorithmWorkspaceWindow", "_market_data_only_available"
    )
    data_click = method_source(
        AREA_PATH, "AlgorithmWorkspaceWindow", "_on_market_data_only_clicked"
    )
    standard = method_source(AREA_PATH, "AlgorithmWorkspaceArea", "_on_start_requested")
    separate = method_source(
        AREA_PATH, "AlgorithmWorkspaceArea", "_on_market_data_only_requested"
    )
    stop = method_source(AREA_PATH, "AlgorithmWorkspaceArea", "_on_stop_requested")
    append = method_source(AREA_PATH, "AlgorithmWorkspaceArea", "_append_workspace")
    advance = method_source(
        CONTROLLER_PATH,
        "AlgorithmWorkspaceController",
        "advance_workspace_broker_market",
    )
    assert "self.start_requested.emit(self.workspace_uid)" in window_click
    assert "self.stop_requested.emit(self.workspace_uid)" in window_click
    assert "market_data_only_requested.emit(self.workspace_uid)" in data_click
    assert "self.start_requested.emit" not in data_click
    assert "self._data_mode == WORKSPACE_DATA_MODE_BROKER" in data_guard
    assert 'str(self._broker or "").upper() == "CTRADER"' in data_guard
    assert 'str(self._account_mode or "").upper() == "DEMO"' in data_guard
    assert "begin_workspace_runtime_start(workspace_uid)" in standard
    assert "begin_workspace_market_data_only_start(workspace_uid)" in separate
    assert "complete_workspace_market_data_only_start(workspace_uid)" in (
        method_source(
            AREA_PATH, "AlgorithmWorkspaceArea", "_complete_market_data_only_start"
        )
    )
    assert "window.market_data_only_requested.connect(" in append
    assert "window.set_market_data_only_active(" in method_source(
        AREA_PATH, "AlgorithmWorkspaceArea", "_sync_workspace_runtime"
    )
    assert "begin_workspace_runtime_stop(workspace_uid)" in stop
    assert 'not getattr(runtime, "_market_data_only", False)' in advance

    class OfflineWorkspace:
        data_mode = "BROKER"
        broker = "CTRADER"
        account_mode = "DEMO"
        account_id = ACCOUNT_ID

    runtime, feed = make_runtime(production_methods())
    controller = make_controller(runtime, OfflineWorkspace())
    with (
        patch("socket.socket.connect", side_effect=AssertionError("TCP blocked")),
        patch("socket.socket.connect_ex", side_effect=AssertionError("TCP blocked")),
        patch("socket.create_connection", side_effect=AssertionError("TCP blocked")),
    ):
        with pytest.raises(RuntimeError, match="not requested"):
            controller.complete_workspace_market_data_only_start(WORKSPACE_ID)
        assert runtime.context.runtime_state == STOPPED
        assert not feed.calls
        controller.begin_workspace_market_data_only_start(WORKSPACE_ID)
        assert runtime.context.runtime_state == STARTING
        controller.complete_workspace_market_data_only_start(WORKSPACE_ID)
        assert runtime.context.runtime_state == RUNNING
        assert len(runtime.chart_model.events) == 2
        assert controller.advance_workspace_broker_market(WORKSPACE_ID) is None
        assert controller.sync_attached_broker_risk_account_snapshots("CTRADER") == {}
        assert controller.risk_sync_count == 0
        assert runtime.algorithm is None
        assert runtime.context.signal_allowed is False
        assert runtime.side_effects == []
        controller.begin_workspace_runtime_stop(WORKSPACE_ID)
        controller.complete_workspace_runtime_stop(WORKSPACE_ID)
        assert runtime.context.runtime_state == STOPPED
        assert feed.unsubscribed == 1
        assert controller.risk_sync_count == 0

    print("T116-58 TEST_ONLY | production GUI/Controller source contract OFFLINE")
    print("standard_start=UNCHANGED_SEPARATE")
    print("data_only_controller_route=PRODUCTION_WIRED")
    print("runtime_start_stop=VERIFIED_FROM_CURRENT_AST")
    print("synthetic_completed_bars=2")
    print("risk_snapshot_sync=NOT_CALLED")
    print("algorithm_signals_execution=NOT_CALLED")
    print("real_broker_requests=0")
    print("network_launch_authorized=NO")
    print("T116-58=GREEN_STATIC_PRODUCTION_GUI_WIRING")


def test_t116_58_real_qt_gui_controller_runtime_offline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Клік справжньої production-кнопки -> Area -> Controller -> Runtime."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6.QtWidgets", reason="LAVRUK PySide6 required")
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication

    from core import algorithm_workspace_area as workspace_area
    from core.algorithm_workspace import WORKSPACE_DATA_MODE_BROKER, AlgorithmWorkspace
    from core.algorithm_workspace_area import (
        AlgorithmWorkspaceArea,
        AlgorithmWorkspaceWindow,
    )

    class NoSessionTableWidths:
        """Не читати або писати widths з поточної Session."""

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)

    workspace = AlgorithmWorkspace(
        workspace_uid="11658000-0000-4000-8000-000000000001",
        display_name="T116-58 DEMO Data Only TEST_ONLY",
        broker="CTRADER",
        account_id=ACCOUNT_ID,
        account_mode="DEMO",
        symbol="EURUSD",
        timeframe="M15",
        algorithm="RailAlgorithm",
        data_mode=WORKSPACE_DATA_MODE_BROKER,
        control_mode="MANUAL",
    )

    class UiBoundProvider(MarketDataProvider):
        """Зіставити тестовий WSP UUID зі synthetic provider UID."""

        def start_workspace(self, **kwargs: object) -> tuple[SimpleNamespace, ...]:
            assert kwargs["workspace_uid"] == workspace.workspace_uid
            return super().start_workspace(**{**kwargs, "workspace_uid": WORKSPACE_ID})

        def is_workspace_broker_connected(self, workspace_uid: str) -> bool:
            assert workspace_uid == workspace.workspace_uid
            return super().is_workspace_broker_connected(WORKSPACE_ID)

        def poll_workspace(self, workspace_uid: str) -> SimpleNamespace | None:
            assert workspace_uid == workspace.workspace_uid
            return super().poll_workspace(WORKSPACE_ID)

        def stop_workspace(self, workspace_uid: str) -> None:
            assert workspace_uid == workspace.workspace_uid
            super().stop_workspace(WORKSPACE_ID)

    class AreaProbe:
        """Ізольована оболонка, що виконує справжні методи Area."""

        def __init__(
            self,
            gui_window: AlgorithmWorkspaceWindow,
            runtime_controller: Any,
        ) -> None:
            self.controller = runtime_controller
            self._windows = {workspace.workspace_uid: gui_window}
            self._historical_summary_shown: set[str] = set()
            self._replay_fast_ui_last_sync: dict[str, object] = {}
            self.errors: list[Exception] = []
            self.sync_count = 0

        def _sync_workspace_runtime(self, _uid: str) -> None:
            self.sync_count += 1
            gui_window = self._windows[_uid]
            gui_window.set_market_data_only_active(
                bool(getattr(runtime, "_market_data_only", False))
            )
            gui_window.set_runtime_state(runtime.context.runtime_state)

        def _show_runtime_error(self, _uid: str, error: Exception) -> None:
            self.errors.append(error)

    for name in (
        "_on_market_data_only_requested",
        "_complete_market_data_only_start",
        "_on_stop_requested",
        "_complete_runtime_stop",
    ):
        setattr(AreaProbe, name, getattr(AlgorithmWorkspaceArea, name))

    def qt_tick() -> None:
        loop = QEventLoop()
        QTimer.singleShot(40, loop.quit)
        loop.exec()
        app.processEvents()

    with (
        patch("socket.socket.connect", side_effect=AssertionError("TCP blocked")),
        patch("socket.socket.connect_ex", side_effect=AssertionError("TCP blocked")),
        patch("socket.create_connection", side_effect=AssertionError("TCP blocked")),
        patch.object(
            workspace_area,
            "TableColumnWidthPersistence",
            NoSessionTableWidths,
        ),
    ):
        runtime, provider = make_runtime(
            production_methods(), provider=UiBoundProvider()
        )
        runtime.context.workspace_uid = workspace.workspace_uid
        controller = make_controller(runtime, workspace)
        window = AlgorithmWorkspaceWindow(workspace)
        probe = AreaProbe(window, controller)
        normal_start_signals: list[str] = []
        window.start_requested.connect(normal_start_signals.append)
        window.market_data_only_requested.connect(
            getattr(probe, "_on_market_data_only_requested")
        )
        window.stop_requested.connect(getattr(probe, "_on_stop_requested"))
        try:
            window.resize(1100, 700)
            window.show()
            app.processEvents()
            assert window.btn_market_data_only.isVisible()
            assert window.btn_market_data_only.isEnabled()
            assert runtime.algorithm is None
            assert runtime.context.runtime_state == STOPPED

            # Заборонити дію для помилкового DEMO/LIVE/IB/REPLAY binding.
            for field, invalid in (
                ("_account_mode", "LIVE"),
                ("_broker", "IB"),
                ("_data_mode", "REPLAY"),
                ("_account_id", ""),
            ):
                original = getattr(window, field)
                setattr(window, field, invalid)
                getattr(window, "_refresh_runtime_ui")()
                assert not window.btn_market_data_only.isEnabled()
                window.btn_market_data_only.click()
                qt_tick()
                assert not provider.started and not provider.calls
                setattr(window, field, original)
                getattr(window, "_refresh_runtime_ui")()
            assert window.btn_market_data_only.isEnabled()

            window.btn_market_data_only.click()
            qt_tick()
            assert not probe.errors, probe.errors
            assert runtime.context.runtime_state == RUNNING
            assert getattr(runtime, "_market_data_only") is True
            assert len(runtime.chart_model.events) == 2
            assert runtime.algorithm is None and runtime.replay_execution is None
            assert runtime.context.signal_allowed is False
            assert not runtime.side_effects
            assert provider.started
            assert controller.risk_sync_count == 0
            assert not normal_start_signals
            assert window.btn_start_stop.isEnabled()
            assert not window.btn_market_data_only.isEnabled()
            assert window.lbl_state.text() == "РИНКОВІ ДАНІ"

            # Штатна кнопка у RUNNING означає лише STOP.
            window.btn_start_stop.click()
            qt_tick()
            assert not probe.errors, probe.errors
            assert runtime.context.runtime_state == STOPPED
            assert getattr(runtime, "_market_data_only") is False
            assert provider.unsubscribed == 1
            assert not provider.started
            assert not runtime.side_effects
            assert not normal_start_signals
            assert window.btn_market_data_only.isEnabled()
            assert probe.sync_count >= 4
        finally:
            if runtime.context.runtime_state == RUNNING:
                runtime.begin_stop("T116-58 cleanup")
                runtime.complete_stop()
            window.close()
            app.processEvents()

    print("T116-58 TEST_ONLY | real Qt production GUI -> Controller -> Runtime OFFLINE")
    print("gui_action=PRODUCTION_BUTTON_CLICKED")
    print("normal_start_signal=NOT_EMITTED")
    print("demo_only_guard=VERIFIED_4_NEGATIVE_BINDINGS")
    print("completed_bars=2_SYNTHETIC")
    print("algorithm_signals_execution=NOT_CALLED")
    print("risk_snapshot_sync=NOT_CALLED")
    print("stop_unsubscribe=EXACTLY_ONCE")
    print("external_tcp=BLOCKED")
    print("real_broker_requests=0")
    print("network_launch_authorized=NO")
    print("T116-58=GREEN_QT_PRODUCTION_GUI_WIRING")
