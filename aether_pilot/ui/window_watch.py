"""Where this program's windows are, in the coordinates that the mouse uses."""

from __future__ import annotations

import sys

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QWidget

from aether_pilot.own_windows import Rect


def visible_window_rects() -> list[Rect]:
    """Every window of ours that a click could hit. Call it from the UI thread."""
    return [
        mouse_rect(widget)
        for widget in QApplication.topLevelWidgets()
        if widget.isVisible()
        and not widget.isMinimized()
        # The overlay covers the whole screen, but clicks go through it
        and not widget.windowFlags() & Qt.WindowType.WindowTransparentForInput
    ]


def mouse_rect(widget: QWidget) -> Rect:
    if sys.platform == "win32" and QApplication.platformName() == "windows":
        import ctypes
        from ctypes import wintypes

        rect = wintypes.RECT()
        user32 = ctypes.WinDLL("user32")  # type: ignore[attr-defined]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        if user32.GetWindowRect(int(widget.winId()), ctypes.byref(rect)):
            return rect.left, rect.top, rect.right, rect.bottom
    # Qt scales sizes on a 150% display while a screen keeps its physical origin
    geo, screen = widget.frameGeometry(), widget.screen()
    if screen is None:  # for a moment, while a display is being disconnected
        return geo.left(), geo.top(), geo.left() + geo.width(), geo.top() + geo.height()
    origin = screen.geometry()
    scale = 1.0 if sys.platform == "darwin" else screen.devicePixelRatio()
    left = origin.left() + round((geo.left() - origin.left()) * scale)
    top = origin.top() + round((geo.top() - origin.top()) * scale)
    return left, top, left + round(geo.width() * scale), top + round(geo.height() * scale)
