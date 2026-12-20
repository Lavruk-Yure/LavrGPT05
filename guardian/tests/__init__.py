"""Ізольовані тести Guardian, без брокерів і торгового ядра."""

import os
import sys
from pathlib import Path


def _configure_qt_fonts():
    """G07-05B-05G-78-06 TEST_ONLY. Налаштовуємо шрифти до першого QApplication."""
    if sys.platform != "win32" or "QT_QPA_FONTDIR" in os.environ:
        return
    root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
    if root:
        fonts = Path(root) / "Fonts"
        if fonts.is_dir():
            os.environ.setdefault("QT_QPA_FONTDIR", str(fonts))


# Окремі тести вибирають offscreen пізніше, під час запуску.
_configure_qt_fonts()
