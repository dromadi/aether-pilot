"""Transparent click-through full-screen overlay for Aether Pilot.

Draws Skydive-style visual feedback directly on top of any desktop app:
- Expanding glowing cyan ripple on clicks
- Highlight boxes with label pills
- Pointer arrows & floating notes
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from PySide6.QtCore import QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

from aether_pilot.actions import AnnotateAction
from aether_pilot.screen import MonitorBounds


@dataclass
class _ClickRipple:
    x: int
    y: int
    label: str
    created_at: float
    duration: float = 0.85


@dataclass
class _ScreenAnnotation:
    kind: str  # "box" | "pointer" | "note"
    x: int
    y: int
    width: int
    height: int
    text: str
    color: str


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
        self._annotations: list[_ScreenAnnotation] = []
        self._pending_target: tuple[int, int, str] | None = None

        screen = QApplication.primaryScreen()
        if screen is not None:
            self.setGeometry(screen.geometry())

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(16)  # ~60 FPS smooth ripple animation

    def add_click_ripple(self, x: int, y: int, label: str = "") -> None:
        self._ripples.append(_ClickRipple(x=x, y=y, label=label, created_at=time.monotonic()))
        self.update()

    def set_pending_target(self, x: int, y: int, label: str = "") -> None:
        """Show an amber target crosshair on screen while waiting for Click Approval."""
        self._pending_target = (x, y, label or "Pending Click")
        self.update()

    def clear_pending_target(self) -> None:
        self._pending_target = None
        self.update()

    def add_annotation(self, action: AnnotateAction, monitor: MonitorBounds) -> None:
        px, py = monitor.norm_to_pixel(action.x, action.y)
        pw = max(24, round((action.width / 1000.0) * monitor.width))
        ph = max(24, round((action.height / 1000.0) * monitor.height))
        self._annotations.append(
            _ScreenAnnotation(
                kind=action.kind,
                x=px - self.x(),
                y=py - self.y(),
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
        if not self._ripples:
            return
        now = time.monotonic()
        self._ripples = [r for r in self._ripples if (now - r.created_at) < r.duration]
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802, ARG002
        if not self._ripples and not self._annotations and self._pending_target is None:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        now = time.monotonic()

        # 0. Draw pending Click Approval crosshair target
        if self._pending_target is not None:
            tx, ty, tlabel = self._pending_target
            lx = tx - self.x()
            ly = ty - self.y()
            amber = QColor("#F59E0B")
            painter.setPen(QPen(amber, 3))
            painter.setBrush(QColor(245, 158, 11, 45))
            painter.drawEllipse(QPointF(lx, ly), 22, 22)
            painter.drawLine(QPointF(lx - 30, ly), QPointF(lx + 30, ly))
            painter.drawLine(QPointF(lx, ly - 30), QPointF(lx, ly + 30))
            self._draw_label_pill(painter, lx + 26, ly - 28, f"Approve: {tlabel}", "#F59E0B", 245)

        # 1. Draw click ripples
        for ripple in self._ripples:
            progress = min(1.0, (now - ripple.created_at) / ripple.duration)
            alpha = int(230 * (1.0 - progress))
            radius = 12 + progress * 38
            lx = ripple.x - self.x()
            ly = ripple.y - self.y()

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

        # 2. Draw persistent annotations
        for ann in self._annotations:
            color = QColor(ann.color)
            if ann.kind == "box":
                rect = QRectF(ann.x - ann.width / 2, ann.y - ann.height / 2, ann.width, ann.height)
                fill = QColor(color)
                fill.setAlpha(32)
                painter.setPen(QPen(color, 3))
                painter.setBrush(fill)
                painter.drawRoundedRect(rect, 10, 10)
                if ann.text:
                    self._draw_label_pill(painter, rect.left(), rect.top() - 32, ann.text, ann.color, 240)
            elif ann.kind == "pointer":
                painter.setPen(QPen(color, 3))
                painter.setBrush(color)
                painter.drawEllipse(QPointF(ann.x, ann.y), 8, 8)
                painter.drawLine(QPointF(ann.x + 8, ann.y - 8), QPointF(ann.x + 36, ann.y - 36))
                if ann.text:
                    self._draw_label_pill(painter, ann.x + 40, ann.y - 52, ann.text, ann.color, 240)
            else:  # note
                self._draw_label_pill(painter, ann.x, ann.y, ann.text or "Note", ann.color, 245)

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

        rect = QRectF(x, y, tw + 20, th + 12)
        bg = QColor(15, 23, 42, min(alpha, 225))
        border = QColor(accent_hex)
        border.setAlpha(alpha)

        painter.setPen(QPen(border, 1.5))
        painter.setBrush(bg)
        painter.drawRoundedRect(rect, 8, 8)

        txt_color = QColor(248, 250, 252, alpha)
        painter.setPen(txt_color)
        painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, text)
