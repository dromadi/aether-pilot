"""Floating Jarvis-style command HUD with collapsible Live Activity Drawer."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from aether_pilot.agent import AgentState
from aether_pilot.config import ActionSpeed, AetherConfig, TargetMode, TTSBackend
from aether_pilot.screen import Area
from aether_pilot.ui.window_watch import mouse_rect

_HUD_STYLESHEET = """
QWidget#HudCard {
    background-color: rgba(15, 23, 42, 240);
    border: 1px solid rgba(56, 189, 248, 130);
    border-radius: 18px;
}
QLineEdit {
    background-color: rgba(30, 41, 59, 225);
    color: #F8FAFC;
    border: 1px solid rgba(148, 163, 184, 75);
    border-radius: 11px;
    padding: 8px 12px;
    font-size: 13px;
}
QLineEdit:focus {
    border: 1px solid #38BDF8;
}
QPlainTextEdit#LogDrawer {
    background-color: rgba(9, 14, 28, 230);
    color: #CBD5E1;
    border: 1px solid rgba(56, 189, 248, 60);
    border-radius: 10px;
    padding: 6px 8px;
    font-family: Consolas, "JetBrains Mono", monospace;
    font-size: 11px;
}
QPushButton {
    background-color: rgba(30, 41, 59, 220);
    color: #E2E8F0;
    border: 1px solid rgba(148, 163, 184, 70);
    border-radius: 10px;
    padding: 6px 10px;
    font-size: 12px;
    font-weight: 600;
}
QPushButton:hover {
    background-color: rgba(51, 65, 85, 240);
    border-color: #38BDF8;
}
QPushButton#MicActive {
    background-color: #7C3AED;
    border-color: #A78BFA;
    color: #FFFFFF;
}
QPushButton#LiveActive {
    background-color: #DC2626;
    border-color: #FCA5A5;
    color: #FFFFFF;
}
QPushButton#TtsActive {
    background-color: rgba(14, 116, 144, 220);
    border-color: #38BDF8;
    color: #FFFFFF;
}
QPushButton#StopBtn {
    background-color: rgba(220, 38, 38, 215);
    border-color: #F87171;
    color: #FFFFFF;
}
QPushButton#ApproveBtn {
    background-color: #059669;
    border-color: #34D399;
    color: #FFFFFF;
}
QComboBox {
    background-color: rgba(30, 41, 59, 220);
    color: #CBD5E1;
    border: 1px solid rgba(148, 163, 184, 70);
    border-radius: 8px;
    padding: 4px 8px;
    font-size: 11px;
}
QLabel#StatusLabel {
    color: #94A3B8;
    font-size: 12px;
}
QLabel#ProviderBadge {
    color: #38BDF8;
    font-size: 11px;
    font-weight: 700;
}
QLabel#TargetBadge {
    color: #A78BFA;
    font-size: 11px;
    font-weight: 700;
}
"""


class FloatingHUD(QWidget):
    """Draggable floating command bar at the bottom center of the screen."""

    READ_FIRST_MS = 500  # Allow does nothing until a new question has been up this long
    MAX_CONFIRM_LINES = 8

    command_submitted = Signal(str)
    mic_toggled = Signal()
    live_toggled = Signal()
    tts_toggled = Signal()
    browser_clicked = Signal()
    new_session_clicked = Signal()
    stop_clicked = Signal()
    pause_toggled = Signal()
    clear_overlay_clicked = Signal()
    settings_clicked = Signal()
    speed_changed = Signal(str)
    confirm_responded = Signal(bool)
    allow_again_clicked = Signal()

    def __init__(self, config: AetherConfig) -> None:
        super().__init__()
        self._place_before: tuple[QPoint, QPoint] | None = None  # to return to after a question
        self._drag_pos: QPoint | None = None
        self._state = AgentState.IDLE
        self.screen_area: Area | None = None  # read by the agent's thread

        # Showing a question must not send what the user is typing elsewhere to our buttons
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setStyleSheet(_HUD_STYLESHEET)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 6, 6, 6)

        self.card = QWidget(self)
        self.card.setObjectName("HudCard")
        outer.addWidget(self.card)

        layout = QVBoxLayout(self.card)
        layout.setContentsMargins(14, 10, 14, 10)
        layout.setSpacing(8)

        # Top row: status orb + title + provider badge + target badge + controls
        top_row = QHBoxLayout()
        top_row.setSpacing(7)

        self.orb = QLabel("●")
        self.orb.setStyleSheet("color: #38BDF8; font-size: 14px;")
        top_row.addWidget(self.orb)

        self.title_lbl = QLabel("Aether Pilot")
        self.title_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.title_lbl.setStyleSheet("color: #F8FAFC; font-weight: 700; font-size: 12px;")
        top_row.addWidget(self.title_lbl)

        self.provider_badge = QLabel("")
        self.provider_badge.setObjectName("ProviderBadge")
        top_row.addWidget(self.provider_badge)

        self.target_badge = QLabel("")
        self.target_badge.setObjectName("TargetBadge")
        top_row.addWidget(self.target_badge)

        top_row.addStretch(1)

        self.speed_combo = QComboBox()
        for sp in ActionSpeed:
            self.speed_combo.addItem(sp.value.capitalize(), sp.value)
        self.speed_combo.currentIndexChanged.connect(
            lambda _: self.speed_changed.emit(str(self.speed_combo.currentData()))
        )
        top_row.addWidget(self.speed_combo)

        self.browser_btn = QPushButton("Browser")
        self.browser_btn.setToolTip("Launch / connect CDP Browser Bridge for 100% exact DOM control")
        self.browser_btn.clicked.connect(self.browser_clicked.emit)
        top_row.addWidget(self.browser_btn)

        self.tts_btn = QPushButton("Voice: Off")
        self.tts_btn.setToolTip("Toggle Jarvis spoken voice replies")
        self.tts_btn.clicked.connect(self.tts_toggled.emit)
        top_row.addWidget(self.tts_btn)

        self.logs_btn = QPushButton("Logs")
        self.logs_btn.setToolTip("Show/hide live agent reasoning & telemetry log")
        self.logs_btn.clicked.connect(self._toggle_log_drawer)
        top_row.addWidget(self.logs_btn)

        self.new_btn = QPushButton("Reset")
        self.new_btn.setToolTip("Clear agent step memory & start fresh")
        self.new_btn.clicked.connect(self.new_session_clicked.emit)
        top_row.addWidget(self.new_btn)

        self.clear_btn = QPushButton("Clear Marks")
        self.clear_btn.clicked.connect(self.clear_overlay_clicked.emit)
        top_row.addWidget(self.clear_btn)

        self.settings_btn = QPushButton("Settings")
        self.settings_btn.clicked.connect(self.settings_clicked.emit)
        top_row.addWidget(self.settings_btn)

        layout.addLayout(top_row)

        # Middle row: mic + text input + run/pause/stop
        input_row = QHBoxLayout()
        input_row.setSpacing(8)

        self.mic_btn = QPushButton("Mic")
        self.mic_btn.setToolTip("Speak one command; it is sent when you stop talking")
        self.mic_btn.clicked.connect(self.mic_toggled.emit)
        input_row.addWidget(self.mic_btn)

        self.live_btn = QPushButton("Live")
        self.live_btn.setToolTip(
            "Talk naturally while Aether Pilot watches your screen (Gemini API key required).\n"
            "Your screen and microphone are streamed to Google until you turn it off."
        )
        self.live_btn.clicked.connect(self.live_toggled.emit)
        input_row.addWidget(self.live_btn)

        self.input_box = QLineEdit()
        self.input_box.setPlaceholderText("Tell Aether Pilot what to do (or steer mid-task)...")
        self.input_box.returnPressed.connect(self._on_submit)
        input_row.addWidget(self.input_box, stretch=1)

        self.send_btn = QPushButton("Go")
        self.send_btn.clicked.connect(self._on_submit)
        input_row.addWidget(self.send_btn)

        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setVisible(False)
        self.pause_btn.clicked.connect(self.pause_toggled.emit)
        input_row.addWidget(self.pause_btn)

        self.stop_btn = QPushButton("Stop (2×Esc)")
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.setVisible(False)
        self.stop_btn.clicked.connect(self.stop_clicked.emit)
        input_row.addWidget(self.stop_btn)

        self.allow_again_btn = QPushButton("Allow again")
        self.allow_again_btn.setObjectName("ApproveBtn")
        self.allow_again_btn.setVisible(False)
        self.allow_again_btn.clicked.connect(self.allow_again_clicked.emit)
        input_row.addWidget(self.allow_again_btn)

        layout.addLayout(input_row)

        # Confirmation banner (hidden unless a risky/click-approval action needs review)
        self.confirm_bar = QWidget()
        confirm_rows = QVBoxLayout(self.confirm_bar)
        confirm_rows.setContentsMargins(0, 2, 0, 0)
        confirm_layout = QHBoxLayout()
        confirm_rows.addLayout(confirm_layout)
        self.confirm_lbl = QLabel("")
        # Names come from web pages and other programs: as rich text they could hide themselves
        self.confirm_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.confirm_lbl.setWordWrap(True)
        self.confirm_lbl.setStyleSheet("color: #FBBF24; font-size: 12px; font-weight: 600;")
        confirm_layout.addWidget(self.confirm_lbl, stretch=1)

        self.approve_btn = QPushButton("Allow")
        self.approve_btn.setObjectName("ApproveBtn")
        self.approve_btn.clicked.connect(lambda: self._resolve_confirm(True))
        # A click must not leave the keyboard here, where Space would answer the next question
        self.approve_btn.setFocusPolicy(Qt.FocusPolicy.TabFocus)
        confirm_layout.addWidget(self.approve_btn)
        self._approve_timer = QTimer(self)
        self._approve_timer.setSingleShot(True)
        self._approve_timer.setInterval(self.READ_FIRST_MS)
        self._approve_timer.timeout.connect(lambda: self.approve_btn.setEnabled(True))

        deny_btn = QPushButton("Deny")
        deny_btn.setObjectName("StopBtn")
        deny_btn.clicked.connect(lambda: self._resolve_confirm(False))
        confirm_layout.addWidget(deny_btn)

        # The exact command or text, whatever its length
        self.confirm_text = QPlainTextEdit()
        self.confirm_text.setObjectName("LogDrawer")
        self.confirm_text.setReadOnly(True)
        confirm_rows.addWidget(self.confirm_text)
        self.confirm_more = QLabel("")
        self.confirm_more.setObjectName("StatusLabel")
        confirm_rows.addWidget(self.confirm_more)

        self.confirm_bar.setVisible(False)
        layout.addWidget(self.confirm_bar)

        # Collapsible Live Activity & Telemetry Drawer
        self.log_drawer = QPlainTextEdit()
        self.log_drawer.setObjectName("LogDrawer")
        self.log_drawer.setReadOnly(True)
        self.log_drawer.setMaximumBlockCount(200)
        self.log_drawer.setFixedHeight(130)
        self.log_drawer.setVisible(False)
        layout.addWidget(self.log_drawer)

        # Bottom status line
        self.status_lbl = QLabel(
            "Ready — press Ctrl+Shift+Space to toggle, double-Esc to emergency stop."
        )
        self.status_lbl.setObjectName("StatusLabel")
        self.status_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.status_lbl.setWordWrap(True)
        layout.addWidget(self.status_lbl)

        # Never let the layout squeeze a button until its text is cut off
        for button in self.findChildren(QPushButton):
            button.setMinimumWidth(button.sizeHint().width())
        self.setFixedWidth(920)
        self.sync_from_config(config)
        self._position_bottom_center()

    def set_remote_mode(self) -> None:
        """An MCP client gives the orders: keep only what the user needs to watch and stop it."""
        for widget in (
            self.provider_badge, self.target_badge, self.speed_combo, self.browser_btn,
            self.tts_btn, self.new_btn, self.clear_btn, self.settings_btn,
            self.mic_btn, self.live_btn, self.input_box, self.send_btn,
        ):
            widget.setVisible(False)
        self.setFixedWidth(560)
        self._position_bottom_center()

    def _position_bottom_center(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        self.adjustSize()
        x = geo.left() + (geo.width() - self.width()) // 2
        y = geo.bottom() - self.height() - 28
        self.move(x, y)

    def _toggle_log_drawer(self) -> None:
        old_bottom = self.y() + self.height()
        self.log_drawer.setVisible(not self.log_drawer.isVisible())
        self.adjustSize()
        self.move(self.x(), max(20, old_bottom - self.height()))

    def append_log(self, line: str) -> None:
        self.log_drawer.appendPlainText(line)

    def clear_log(self) -> None:
        self.log_drawer.clear()

    def _on_submit(self) -> None:
        text = self.input_box.text().strip()
        if text:
            self.input_box.clear()
            self.command_submitted.emit(text)

    def _resolve_confirm(self, allowed: bool) -> None:
        self._hide_confirmation()
        self.confirm_responded.emit(allowed)

    def sync_from_config(self, config: AetherConfig) -> None:
        self.provider_badge.setText(f"{config.provider.value} · {config.model}")
        mode_tag = "Android ADB" if config.target_mode == TargetMode.ANDROID else "Desktop"
        layers: list[str] = []
        if config.enable_accessibility_tree:
            layers.append("AX")
        if config.enable_browser_bridge and config.target_mode == TargetMode.DESKTOP:
            layers.append("CDP")
        if layers:
            mode_tag += " · " + "+".join(layers)
        if config.click_approval_mode:
            mode_tag += " · Approval"
        self.target_badge.setText(f"[{mode_tag}]")
        self.browser_btn.setVisible(config.target_mode == TargetMode.DESKTOP)

        with QSignalBlocker(self.speed_combo):
            idx = self.speed_combo.findData(config.action_speed.value)
            if idx >= 0:
                self.speed_combo.setCurrentIndex(idx)

        tts_on = config.tts_backend != TTSBackend.OFF
        self._restyle(self.tts_btn, "TtsActive" if tts_on else "", "Voice: On" if tts_on else "Voice: Off")

    def update_provider_badge(self, config: AetherConfig) -> None:
        self.sync_from_config(config)

    @staticmethod
    def _restyle(button: QPushButton, name: str, text: str) -> None:
        button.setObjectName(name)
        button.setText(text)
        button.style().unpolish(button)
        button.style().polish(button)
        button.setMinimumWidth(button.sizeHint().width())

    def set_mic_active(self, active: bool) -> None:
        self._restyle(self.mic_btn, "MicActive" if active else "", "Listening..." if active else "Mic")

    def set_live_active(self, active: bool, mic_muted: bool = False) -> None:
        """While live, the Mic button mutes and unmutes instead of recording a command."""
        self._restyle(self.live_btn, "LiveActive" if active else "", "End Live" if active else "Live")
        if active:
            self._restyle(self.mic_btn, "" if mic_muted else "MicActive", "Unmute" if mic_muted else "Mute")
        else:
            self.set_mic_active(False)

    def set_status(self, message: str, state: AgentState | None = None) -> None:
        self.status_lbl.setText(message)
        if state is not None:
            self._state = state
            if state != AgentState.WAITING_CONFIRMATION and not self.confirm_bar.isHidden():
                self._hide_confirmation()  # answered, or replaced by a new instruction
            active = state in (
                AgentState.RUNNING,
                AgentState.PAUSED,
                AgentState.WAITING_CONFIRMATION,
            )
            self.stop_btn.setVisible(active)
            self.pause_btn.setVisible(active and state != AgentState.WAITING_CONFIRMATION)
            self.pause_btn.setText("Resume" if state == AgentState.PAUSED else "Pause")

            orb_colors = {
                AgentState.IDLE: "#38BDF8",
                AgentState.RUNNING: "#10B981",
                AgentState.PAUSED: "#F59E0B",
                AgentState.WAITING_CONFIRMATION: "#F59E0B",
                AgentState.WAITING_USER: "#A78BFA",
            }
            self.orb.setStyleSheet(f"color: {orb_colors[state]}; font-size: 14px;")

    def show_confirmation(self, reason: str) -> None:
        """Ask for permission. Lines after the first are the exact text it is about."""
        self.show()  # the user may have hidden it
        question, _, text = reason.partition("\n")
        self.confirm_lbl.setText(f"Review required: {question}")
        self.confirm_text.setPlainText(text)
        self.confirm_text.setVisible(bool(text))
        self.confirm_more.setVisible(False)
        # A second click meant for the previous question must not answer this one
        self.approve_btn.setEnabled(False)
        self._approve_timer.start()
        place = self.pos()
        if self._place_before is not None and place == self._place_before[1]:
            place = self._place_before[0]  # this question replaces one that is still shown
        self.confirm_bar.setVisible(True)
        if text:
            self._fit_confirm_text()
        self._fit_height()
        area = self.screen().availableGeometry()  # the whole question must be on the screen
        self.move(place.x(), max(area.top(), min(place.y(), area.bottom() - self.height())))
        self._place_before = (place, self.pos())
        self.raise_()  # a window opened since may cover the Allow button

    def open(self) -> None:
        """Show the window and give it the keyboard, because the user asked for it."""
        self.show()
        self.raise_()
        self.activateWindow()
        self.input_box.setFocus()

    def _hide_confirmation(self) -> None:
        self.confirm_bar.setVisible(False)
        self._fit_height()
        if self._place_before is not None:
            before, moved_to = self._place_before
            self._place_before = None
            if self.pos() == moved_to:  # unless the user dragged it somewhere else
                self.move(before)

    def _fit_height(self) -> None:
        for layout in (self.confirm_bar.layout(), self.card.layout(), self.layout()):
            layout.invalidate()
            layout.activate()
        self.adjustSize()

    def _fit_confirm_text(self) -> None:
        """Make the box as tall as its text, up to a limit, and say when there is more."""
        box = self.confirm_text
        box.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)  # it takes width
        self._fit_height()
        lines = round(box.document().size().height())  # counts wrapped lines
        shown = min(lines, self.MAX_CONFIRM_LINES)
        around = box.height() - box.viewport().height() + 2 * round(box.document().documentMargin())
        box.setFixedHeight(shown * box.fontMetrics().lineSpacing() + around)
        if lines > shown:
            box.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
            self.confirm_more.setText(f"There is more below: scroll to read all {lines} lines.")
            self.confirm_more.setVisible(True)

    # Allow dragging the frameless HUD anywhere on screen
    def _note_area(self) -> None:
        """Keep `screen_area` up to date, in the coordinates that the mouse uses."""
        self.screen_area = mouse_rect(self) if self.isVisible() else None

    def event(self, event) -> bool:
        handled = super().event(event)
        if event.type() in (
            QEvent.Type.Move, QEvent.Type.Resize, QEvent.Type.Show, QEvent.Type.Hide
        ):
            self._note_area()
        return handled

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_pos is not None and event.buttons() & Qt.MouseButton.LeftButton:
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._drag_pos = None
        event.accept()
