"""T116-57 TEST_ONLY — окрема GUI-дія Market Data Only без змін production.

Звичайний START не перенаправляємо. Qt-тест не відкриває брокерські
з'єднання, не створює алгоритм і не записує Session.
"""

from __future__ import annotations

import ast
from pathlib import Path
from types import SimpleNamespace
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

ROOT = Path(__file__).resolve().parents[2]
AREA_PATH = ROOT / "core" / "algorithm_workspace_area.py"
RUNTIME_PATH = ROOT / "core" / "workspace_runtime.py"


def method_source(path: Path, class_name: str, method_name: str) -> str:
    """Повернути фактичний метод production-класу для контролю маршруту."""
    source = path.read_text(encoding="utf-8-sig")
    tree = ast.parse(source)
    source_lines = source.splitlines()
    for item in tree.body:
        if not isinstance(item, ast.ClassDef) or item.name != class_name:
            continue
        for node in item.body:
            if isinstance(node, ast.FunctionDef) and node.name == method_name:
                end_lineno = node.end_lineno
                assert end_lineno is not None
                return "\n".join(source_lines[node.lineno - 1 : end_lineno])  # noqa
    raise AssertionError(f"Missing {class_name}.{method_name}")


def test_t116_57_separate_gui_action_source_contract() -> None:
    """Штатний START окремий; GUI не викликає Runtime напряму."""
    click = method_source(
        AREA_PATH, "AlgorithmWorkspaceWindow", "_on_start_stop_clicked"
    )
    request = method_source(AREA_PATH, "AlgorithmWorkspaceArea", "_on_start_requested")
    finish = method_source(
        AREA_PATH, "AlgorithmWorkspaceArea", "_complete_runtime_start"
    )
    data_only = method_source(
        RUNTIME_PATH, "WorkspaceRuntime", "begin_market_data_only_start"
    )
    complete = method_source(RUNTIME_PATH, "WorkspaceRuntime", "complete_start")

    assert "self.start_requested.emit(self.workspace_uid)" in click
    assert "self.stop_requested.emit(self.workspace_uid)" in click
    assert "begin_workspace_runtime_start(workspace_uid)" in request
    assert "complete_workspace_runtime_start(workspace_uid)" in finish
    area_source = AREA_PATH.read_text(encoding="utf-8-sig")
    assert "begin_market_data_only_start" not in area_source
    gui_wired = "window.market_data_only_requested.connect(" in area_source
    if gui_wired:
        separate = method_source(
            AREA_PATH, "AlgorithmWorkspaceArea", "_on_market_data_only_requested"
        )
        assert "begin_workspace_market_data_only_start(workspace_uid)" in separate
        separate_click = method_source(
            AREA_PATH, "AlgorithmWorkspaceWindow", "_on_market_data_only_clicked"
        )
        assert "self.start_requested.emit" not in separate_click
    assert "self.begin_start()" in data_only
    assert "self._market_data_only = True" in data_only
    assert "self._complete_market_data_only_start()" in complete
    assert "self._complete_broker_start()" in complete

    print("T116-57 TEST_ONLY | production GUI action contract OFFLINE")
    print("normal_start=UNCHANGED_STANDARD_START_REQUESTED")
    print(
        "market_data_only_gui="
        + ("SEPARATE_CONTROLLER_WIRING" if gui_wired else "NOT_PRODUCTION_WIRED")
    )
    print("market_data_only_runtime=EXPLICIT_OPT_IN_AVAILABLE")
    print("real_broker_requests=0")
    print("production_changes=0")
    print("T116-57=GREEN_STATIC_GUI_ACTION_CONTRACT")


def test_t116_57_real_qt_isolated_market_data_only_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Справжня Qt WSP: окрема тестова дія запускає data-only runtime."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6.QtWidgets", reason="LAVRUK PySide6 required")
    from PySide6.QtCore import QEventLoop, QTimer
    from PySide6.QtWidgets import QApplication, QPushButton

    from core import algorithm_workspace_area as workspace_area
    from core.algorithm_workspace import WORKSPACE_DATA_MODE_BROKER, AlgorithmWorkspace
    from core.algorithm_workspace_area import AlgorithmWorkspaceWindow

    class NoSessionTableWidths:
        """Вимкнути читання та запис збережених ширин таблиць GUI."""

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)

    workspace = AlgorithmWorkspace(
        workspace_uid="11657000-0000-4000-8000-000000000001",
        display_name="T116-57 Market Data Only TEST_ONLY",
        broker="CTRADER",
        account_id=ACCOUNT_ID,
        account_mode="DEMO",
        symbol="EURUSD",
        timeframe="M15",
        algorithm="RailAlgorithm",  # Конфігурація існує, але не запускається.
        data_mode=WORKSPACE_DATA_MODE_BROKER,
        control_mode="MANUAL",
    )

    class UiBoundProvider(MarketDataProvider):
        """Зіставити реальний UUID GUI з тестовим UID синтетичного feed."""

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
        window = AlgorithmWorkspaceWindow(workspace)
        test_button = QPushButton("TEST_ONLY Market Data Only", window)
        test_button.setObjectName("btnT11657MarketDataOnly_TEST_ONLY")
        normal_start_signals: list[str] = []
        stop_signals: list[str] = []
        completed: list[str] = []
        callback_errors: list[Exception] = []

        def finish_start() -> None:
            try:
                runtime.complete_start()
                window.set_runtime_state(RUNNING)
                completed.append("RUNNING")
            # noinspection PyBroadException
            except Exception as exc:
                callback_errors.append(exc)

        def start_data_only() -> None:
            try:
                assert runtime.context.runtime_state == STOPPED
                runtime.begin_market_data_only_start()
                window.set_runtime_state(STARTING)
                QTimer.singleShot(0, finish_start)
            # noinspection PyBroadException
            except Exception as exc:
                callback_errors.append(exc)

        def stop_data_only(uid: str) -> None:
            try:
                assert uid == workspace.workspace_uid
                stop_signals.append(uid)
                runtime.begin_stop("T116-57 GUI STOP")
                runtime.complete_stop()
                window.set_runtime_state(STOPPED)
            # noinspection PyBroadException
            except Exception as exc:
                callback_errors.append(exc)

        def qt_tick() -> None:
            loop = QEventLoop()
            QTimer.singleShot(40, loop.quit)
            loop.exec()
            app.processEvents()

        test_button.clicked.connect(start_data_only)
        window.start_requested.connect(normal_start_signals.append)
        window.stop_requested.connect(stop_data_only)
        try:
            window.resize(1000, 660)
            window.show()
            test_button.show()
            app.processEvents()
            assert window.account_binding() == (
                "CTRADER",
                ACCOUNT_ID,
                WORKSPACE_DATA_MODE_BROKER,
            )
            assert runtime.algorithm is None
            assert runtime.context.runtime_state == STOPPED
            assert runtime.context.workspace_uid == window.workspace_uid

            # Тільки окрема тестова дія: штатний START не натискаємо.
            test_button.click()
            qt_tick()
            assert not callback_errors, callback_errors
            assert completed == ["RUNNING"]
            assert runtime.context.runtime_state == RUNNING
            assert getattr(runtime, "_market_data_only") is True
            assert len(runtime.chart_model.events) == 2
            assert runtime.context.signal_allowed is False
            assert runtime.algorithm is None
            assert runtime.replay_execution is None
            assert runtime.side_effects == []
            assert normal_start_signals == []
            assert provider.started

            # Штатна кнопка у RUNNING має викликати STOP, не новий START.
            assert window.btn_start_stop.isEnabled()
            window.btn_start_stop.click()
            qt_tick()
            assert not callback_errors, callback_errors
            assert stop_signals == [workspace.workspace_uid]
            assert runtime.context.runtime_state == STOPPED
            assert getattr(runtime, "_market_data_only") is False
            assert provider.unsubscribed == 1
            assert not provider.started
            assert normal_start_signals == []
            assert runtime.side_effects == []
        finally:
            if runtime.context.runtime_state == RUNNING:
                runtime.begin_stop("T116-57 cleanup")
                runtime.complete_stop()
            window.close()
            app.processEvents()

    print("T116-57 TEST_ONLY | actual Qt separate data-only action OFFLINE")
    print("gui_component=ALGORITHM_WORKSPACE_WINDOW")
    print("test_only_button=SEPARATE_FROM_NORMAL_START")
    print("qt_callback=START_COMPLETE_STOP_VERIFIED")
    print("completed_bars=2_SYNTHETIC")
    print("rail_algorithm=NOT_CREATED")
    print("signals_replay_profit_execution=NOT_CALLED")
    print("normal_start_signal=NOT_EMITTED")
    print("stop_unsubscribe=EXACTLY_ONCE")
    print("real_broker_requests=0")
    print("production_changes=0")
    print("network_launch_authorized=NO")
    print("T116-57=GREEN_QT_ISOLATED_MARKET_DATA_ONLY_ACTION")
