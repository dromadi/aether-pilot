"""Transparent click-through full-screen overlay for Aether Pilot.

Draws Skydive-style visual feedback directly on top of any desktop app:
- Expanding glowing cyan ripple on clicks
- Animated drag trajectory trails
- Amber target crosshair preview for Click Approval Mode
- Screen-edge clamped highlight boxes, pointer arrows & floating notes
"""

from __future__ import annotations

import math
import sys
import time
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

from aether_pilot.actions import AnnotateAction
from aether_pilot.screen import Area, MonitorBounds


@dataclass
class _ClickRipple:
    x: int
    y: int
    label: str
    created_at: float
    duration: float = 0.85


@dataclass
class _DragTrail:
    sx: int
    sy: int
    ex: int
    ey: int
    label: str
    created_at: float
    duration: float = 1.1


@dataclass
class _ScreenAnnotation:
    kind: str  # "box" | "pointer" | "note"
    x: int
    y: int
    width: int
    height: int
    text: str
    color: str


def exclude_from_capture(window: QWidget) -> bool:
    """Leave a window out of screenshots, so the model sees what is under it.

    Returns False where the system cannot do that (only Windows 10 2004 and newer can).
    """
    if sys.platform != "win32":
        return False
    import ctypes

    user32 = ctypes.WinDLL("user32")
    user32.SetWindowDisplayAffinity.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
    return bool(user32.SetWindowDisplayAffinity(int(window.winId()), 0x11))


class ScreenOverlay(QWidget):
    """Frameless, always-on-top, click-through transparent desktop overlay."""

    def __init__(self) -> None:
        super().__init__()
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._ripples: list[_ClickRipple] = []
        self._drag_trails: list[_DragTrail] = []
        self._annotations: list[_ScreenAnnotation] = []
        self._pending_target: tuple[int, int, str] | None = None
        self.active_marks: tuple[Area, ...] = ()  # read by the agent's thread
        self._captured = not exclude_from_capture(self)

        self.sync_screen_geometry()
        screen = QApplication.primaryScreen()
        if screen is not None:  # a monitor was connected, removed or rescaled
            screen.virtualGeometryChanged.connect(lambda _: self.sync_screen_geometry())

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(16)  # ~60 FPS smooth ripple animation

    def sync_screen_geometry(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is not None:
            virtual_geo = screen.virtualGeometry()
            self.setGeometry(virtual_geo if not virtual_geo.isEmpty() else screen.geometry())

    def _to_local(self, x: float, y: float) -> tuple[int, int]:
        """Convert mouse coordinates to this widget's.

        On Windows and Linux the mouse works in physical pixels while Qt draws in scaled ones
        (a screen keeps its physical origin), so on a 150% display they differ by that factor.
        """
        scale, left, top = self._screen_scale(x, y)
        return (
            round(left + (x - left) / scale) - self.x(),
            round(top + (y - top) / scale) - self.y(),
        )

    @staticmethod
    def _screen_scale(x: float, y: float) -> tuple[float, int, int]:
        """(scale, left, top) of the screen that contains a mouse position."""
        if sys.platform == "darwin":
            return 1.0, 0, 0  # both use points
        for screen in QApplication.screens():
            geo, scale = screen.geometry(), screen.devicePixelRatio()
            if (
                0 <= x - geo.left() <= geo.width() * scale
                and 0 <= y - geo.top() <= geo.height() * scale
            ):
                return scale, geo.left(), geo.top()
        return 1.0, 0, 0

    def _mark(self, *points: tuple[int, int]) -> None:
        """Remember where moving marks are drawn, unless screenshots leave them out anyway."""
        if self._captured:
            xs, ys = [p[0] for p in points], [p[1] for p in points]
            area = (min(xs) - 100, min(ys) - 100, max(xs) + 400, max(ys) + 100)
            self.active_marks = (*self.active_marks, area)

    def add_click_ripple(self, x: int, y: int, label: str = "") -> None:
        self._mark((x, y))
        x, y = self._to_local(x, y)
        self._ripples.append(_ClickRipple(x=x, y=y, label=label, created_at=time.monotonic()))
        self.update()

    def add_drag_trail(self, sx: int, sy: int, ex: int, ey: int, label: str = "") -> None:
        self._mark((sx, sy), (ex, ey))
        sx, sy = self._to_local(sx, sy)
        ex, ey = self._to_local(ex, ey)
        self._drag_trails.append(
            _DragTrail(sx=sx, sy=sy, ex=ex, ey=ey, label=label, created_at=time.monotonic())
        )
        self.update()

    def set_pending_target(self, x: int, y: int, label: str = "") -> None:
        """Show an amber target crosshair on screen while waiting for Click Approval."""
        self._pending_target = (*self._to_local(x, y), label or "Pending Click")
        self.update()

    def clear_pending_target(self) -> None:
        self._pending_target = None
        self.update()

    def add_annotation(self, action: AnnotateAction, monitor: MonitorBounds) -> None:
        px, py = monitor.norm_to_pixel(action.x, action.y)
        scale = self._screen_scale(px, py)[0]
        px, py = self._to_local(px, py)
        pw = max(24, round((action.width / 1000.0) * monitor.target_width / scale))
        ph = max(24, round((action.height / 1000.0) * monitor.target_height / scale))
        self._annotations.append(
            _ScreenAnnotation(
                kind=action.kind,
                x=px,
                y=py,
                width=pw,
                height=ph,
                text=action.text,
                color=action.color or "#38BDF8",
            )
        )
        self.update()

    def clear_annotations(self) -> None:
        self._annotations.clear()
        self.update()

    def _tick(self) -> None:
        if not self._ripples and not self._drag_trails:
            return
        now = time.monotonic()
        self._ripples = [r for r in self._ripples if (now - r.created_at) < r.duration]
        self._drag_trails = [t for t in self._drag_trails if (now - t.created_at) < t.duration]
        if not self._ripples and not self._drag_trails:
            self.active_marks = ()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802, ARG002
        if (
            not self._ripples
            and not self._drag_trails
            and not self._annotations
            and self._pending_target is None
        ):
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        now = time.monotonic()

        # 0. Draw pending Click Approval crosshair target
        if self._pending_target is not None:
            tx, ty, tlabel = self._pending_target
            lx = tx
            ly = ty
            amber = QColor("#F59E0B")
            painter.setPen(QPen(amber, 3))
            painter.setBrush(QColor(245, 158, 11, 45))
            painter.drawEllipse(QPointF(lx, ly), 22, 22)
            painter.drawLine(QPointF(lx - 30, ly), QPointF(lx + 30, ly))
            painter.drawLine(QPointF(lx, ly - 30), QPointF(lx, ly + 30))
            self._draw_label_pill(painter, lx + 26, ly - 28, f"Approve: {tlabel}", "#F59E0B", 245)

        # 1. Draw drag trails with directional arrow head
        for trail in self._drag_trails:
            progress = min(1.0, (now - trail.created_at) / trail.duration)
            alpha = int(220 * (1.0 - progress))
            sx, sy = trail.sx, trail.sy
            ex, ey = trail.ex, trail.ey

            line_col = QColor("#38BDF8")
            line_col.setAlpha(alpha)
            painter.setPen(QPen(line_col, 3, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(sx, sy), QPointF(ex, ey))

            angle = math.atan2(ey - sy, ex - sx)
            head_len = 12.0
            p1 = QPointF(
                ex - head_len * math.cos(angle - math.pi / 6),
                ey - head_len * math.sin(angle - math.pi / 6),
            )
            p2 = QPointF(
                ex - head_len * math.cos(angle + math.pi / 6),
                ey - head_len * math.sin(angle + math.pi / 6),
            )
            painter.setPen(QPen(line_col, 3))
            painter.drawLine(QPointF(ex, ey), p1)
            painter.drawLine(QPointF(ex, ey), p2)
            if trail.label:
                self._draw_label_pill(painter, ex + 12, ey - 24, trail.label, "#38BDF8", alpha)

        # 2. Draw click ripples
        for ripple in self._ripples:
            progress = min(1.0, (now - ripple.created_at) / ripple.duration)
            alpha = int(230 * (1.0 - progress))
            radius = 12 + progress * 38
            lx = ripple.x
            ly = ripple.y

            ring_color = QColor("#38BDF8")
            ring_color.setAlpha(alpha)
            painter.setPen(QPen(ring_color, 3))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(lx, ly), radius, radius)

            dot_color = QColor("#7DD3FC")
            dot_color.setAlpha(alpha)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(dot_color)
            painter.drawEllipse(QPointF(lx, ly), 5, 5)

            if ripple.label:
                self._draw_label_pill(painter, lx + 14, ly - 24, ripple.label, "#38BDF8", alpha)

        # 3. Draw persistent annotations
        for ann in self._annotations:
            color = QColor(ann.color)
            if not color.isValid():
                color = QColor("#38BDF8")
            if ann.kind == "box":
                rect = QRectF(ann.x - ann.width / 2, ann.y - ann.height / 2, ann.width, ann.height)
                fill = QColor(color)
                fill.setAlpha(32)
                painter.setPen(QPen(color, 3))
                painter.setBrush(fill)
                painter.drawRoundedRect(rect, 10, 10)
                if ann.text:
                    self._draw_label_pill(
                        painter, rect.left(), rect.top() - 34, ann.text, color.name(), 240
                    )
            elif ann.kind == "pointer":
                painter.setPen(QPen(color, 3))
                painter.setBrush(color)
                painter.drawEllipse(QPointF(ann.x, ann.y), 8, 8)
                painter.drawLine(QPointF(ann.x + 8, ann.y - 8), QPointF(ann.x + 36, ann.y - 36))
                if ann.text:
                    self._draw_label_pill(
                        painter, ann.x + 40, ann.y - 52, ann.text, color.name(), 240
                    )
            else:  # note
                self._draw_label_pill(
                    painter, ann.x, ann.y, ann.text or "Note", color.name(), 245
                )

        painter.end()

    def _draw_label_pill(
        self,
        painter: QPainter,
        x: float,
        y: float,
        text: str,
        accent_hex: str,
        alpha: int,
    ) -> None:
        font = QFont("Segoe UI", 10, QFont.Weight.DemiBold)
        painter.setFont(font)
        fm = painter.fontMetrics()
        tw = fm.horizontalAdvance(text)
        th = fm.height()

        pill_w = tw + 20
        pill_h = th + 12
        # Clamp inside overlay viewport so labels never clip off screen edges
        clamped_x = max(8.0, min(float(self.width()) - pill_w - 8.0, x))
        clamped_y = max(8.0, min(float(self.height()) - pill_h - 8.0, y))

        rect = QRectF(clamped_x, clamped_y, pill_w, pill_h)
        bg = QColor(15, 23, 42, min(alpha, 225))
        border = QColor(accent_hex)
        border.setAlpha(alpha)

        painter.setPen(QPen(border, 1.5))
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 8, 8)

        txt_color = QColor(248, 250, 252, alpha)
        painter.setPen(txt_color)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
