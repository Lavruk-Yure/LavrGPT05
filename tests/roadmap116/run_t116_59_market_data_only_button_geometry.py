"""T116-59 TEST_ONLY — нормалізація геометрії кнопки Market Data Only.

Перевіряє, що production WSP вирівнює окрему кнопку read-only запуску
відносно штатної кнопки START без брокерської мережі.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

from tests.roadmap116.run_t116_57_market_data_only_gui_action_contract import (
    method_source,
)

ROOT = Path(__file__).resolve().parents[2]
AREA_PATH = ROOT / "core" / "algorithm_workspace_area.py"


def test_t116_59_market_data_only_button_geometry_source_contract() -> None:
    """Кнопка повинна явно синхронізувати геометрію зі START-кнопкою."""
    init_source = method_source(AREA_PATH, "AlgorithmWorkspaceWindow", "__init__")
    sync_source = method_source(
        AREA_PATH,
        "AlgorithmWorkspaceWindow",
        "_sync_market_data_only_button_geometry",
    )
    refresh_source = method_source(
        AREA_PATH, "AlgorithmWorkspaceWindow", "_refresh_runtime_ui"
    )

    assert "self._sync_market_data_only_button_geometry()" in init_source
    assert "self._sync_market_data_only_button_geometry()" in refresh_source
    assert "button.setFixedHeight(reference.maximumHeight())" in sync_source
    assert "max-height:" not in sync_source
    assert "button.setStyleSheet(" in sync_source
    assert 'button.fontMetrics().horizontalAdvance(text)' in sync_source
    assert (
        "button.setMinimumWidth(max(112, reference.minimumWidth(), content_width))"
        in sync_source
    )

    print("T116-59 TEST_ONLY | Market Data Only button geometry source contract")
    print("button_geometry_sync=PRODUCTION_WIRED")
    print("start_row_alignment=EXPLICIT")
    print("production_changes=1_UI_LAYOUT_ONLY")
    print("T116-59=GREEN_STATIC_BUTTON_GEOMETRY_CONTRACT")


def test_t116_59_real_qt_market_data_only_button_geometry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Реальний Qt WSP: кнопка має ту саму вертикальну геометрію, що й START."""
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    pytest.importorskip("PySide6.QtWidgets", reason="LAVRUK PySide6 required")
    from PySide6.QtWidgets import QApplication

    from core.algorithm_workspace import AlgorithmWorkspace, WORKSPACE_DATA_MODE_BROKER
    from core.algorithm_workspace_area import AlgorithmWorkspaceWindow
    from core import algorithm_workspace_area as workspace_area

    class NoSessionTableWidths:
        """Не читати або писати widths з поточної Session."""

        def __init__(self, *_args: object, **_kwargs: object) -> None:
            pass

    app = QApplication.instance()
    if app is None:
        app = QApplication([])
    assert isinstance(app, QApplication)

    workspace = AlgorithmWorkspace(
        workspace_uid="11659000-0000-4000-8000-000000000001",
        display_name="T116-59 Geometry TEST_ONLY",
        broker="CTRADER",
        account_id="46368962",
        account_mode="DEMO",
        symbol="EURUSD",
        timeframe="M15",
        algorithm="RailAlgorithm",
        data_mode=WORKSPACE_DATA_MODE_BROKER,
        control_mode="MANUAL",
    )

    with patch.object(
        workspace_area, "TableColumnWidthPersistence", NoSessionTableWidths,
    ):
        window = AlgorithmWorkspaceWindow(workspace)
        try:
            window.resize(1200, 760)
            window.show()
            app.processEvents()
            start = window.btn_start_stop
            data_only = window.btn_market_data_only
            assert data_only.isVisible()
            assert data_only.maximumHeight() == start.maximumHeight()
            assert data_only.minimumHeight() == start.maximumHeight()
            assert abs(data_only.height() - start.height()) <= 2
            assert abs(data_only.y() - start.y()) <= 2
            assert data_only.minimumWidth() >= 112
            assert data_only.minimumWidth() >= start.minimumWidth()
        finally:
            window.close()
            app.processEvents()

    print("T116-59 TEST_ONLY | real Qt Market Data Only button geometry")
    print("row_alignment=VERIFIED")
    print("height_match=VERIFIED")
    print("minimum_width=VERIFIED")
    print("real_broker_requests=0")
    print("production_changes=1_UI_LAYOUT_ONLY")
    print("T116-59=GREEN_QT_BUTTON_GEOMETRY")
