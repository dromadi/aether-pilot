"""The small floating card: ask, read the answer, and stop. Everything else is behind one button."""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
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
QLineEdit#AskBox {
    background-color: transparent;
    border: none;
    padding: 4px 2px;
    font-size: 15px;
}
QPushButton#Plain {
    background-color: transparent;
    border: none;
    color: #94A3B8;
    font-size: 14px;
    padding: 6px 8px;
}
QPushButton#Plain:hover, QPushButton#Plain:checked {
    background-color: rgba(51, 65, 85, 240);
    color: #F8FAFC;
}
QPushButton#Plain:focus {
    border: 1px solid #38BDF8;
}
QScrollArea#MessageArea, QLabel#Message {
    background-color: transparent;
    color: #F8FAFC;
    font-size: 15px;
}
QScrollBar:vertical {
    background: transparent;
    width: 10px;
}
QScrollBar::handle:vertical {
    background: rgba(148, 163, 184, 140);
    border-radius: 4px;
    min-height: 24px;
}
QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
    height: 0px;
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


_STATE_COLORS = {
    AgentState.IDLE: "#38BDF8",
    AgentState.RUNNING: "#10B981",
    AgentState.PAUSED: "#F59E0B",
    AgentState.WAITING_CONFIRMATION: "#F59E0B",
    AgentState.WAITING_USER: "#A78BFA",
}

_PLACEHOLDERS = {
    AgentState.RUNNING: "Add an instruction...",
    AgentState.PAUSED: "Add an instruction...",
    AgentState.WAITING_USER: "Type your answer...",
}


def orb_pixmap(color: str, size: int) -> QPixmap:
    """The logo; its colour shows what the agent is doing."""
    pix = QPixmap(size, size)
    pix.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pix)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(30, 41, 59))
    painter.drawEllipse(size // 16, size // 16, size * 7 // 8, size * 7 // 8)
    painter.setBrush(QColor(color))
    painter.drawEllipse(size // 4, size // 4, size // 2, size // 2)
    painter.end()
    return pix


class FloatingHUD(QWidget):
    """Draggable card at the bottom center, where it covers no tabs, menus or address bar."""

    WIDTH = 460
    MAX_MESSAGE_HEIGHT = 220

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
    close_clicked = Signal()
    speed_changed = Signal(str)
    confirm_responded = Signal(bool)
    allow_again_clicked = Signal()

    def __init__(self, config: AetherConfig) -> None:
        super().__init__()
        self._placed: QPoint | None = None  # where we last put the window ourselves
        self._anchor = 0  # the edge that stays in place when the height changes
        self._grows_up = True
        self._remote = False
        self._live = False
        self._recording = False
        self._asked_before = False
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
        layout.setContentsMargins(12, 10, 12, 10)
        layout.setSpacing(8)

        # What to do. It never moves behind a menu, and neither do the Stop buttons below.
        ask_row = QHBoxLayout()
        ask_row.setSpacing(6)

        self.orb = QLabel()
        ask_row.addWidget(self.orb)

        self.title_lbl = QLabel("Aether Pilot")  # instead of the box when an MCP client asks
        self.title_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.title_lbl.setStyleSheet("color: #F8FAFC; font-weight: 700; font-size: 13px;")
        self.title_lbl.setVisible(False)
        ask_row.addWidget(self.title_lbl, stretch=1)

        self.input_box = QLineEdit()
        self.input_box.setObjectName("AskBox")
        self.input_box.setAccessibleName("Tell Aether Pilot what to do")
        self.input_box.returnPressed.connect(self._on_submit)
        self.input_box.textChanged.connect(lambda text: self.send_btn.setVisible(bool(text.strip())))
        ask_row.addWidget(self.input_box, stretch=1)

        self.send_btn = QPushButton("Go")
        self.send_btn.setVisible(False)
        self.send_btn.clicked.connect(self._on_submit)
        ask_row.addWidget(self.send_btn)

        self.mic_btn = QPushButton("Mic")
        self.mic_btn.setToolTip("Speak one command; it is sent when you stop talking")
        self.mic_btn.clicked.connect(self.mic_toggled.emit)
        ask_row.addWidget(self.mic_btn)

        self.more_btn = QPushButton("•••")
        self.more_btn.setObjectName("Plain")
        self.more_btn.setCheckable(True)
        self.more_btn.setToolTip("More: Live, browser, voice, speed, log and settings")
        self.more_btn.setAccessibleName("More")
        self.more_btn.toggled.connect(self._refresh)
        ask_row.addWidget(self.more_btn)

        self.close_btn = QPushButton("×")
        self.close_btn.setObjectName("Plain")
        self.close_btn.setToolTip("Hide this window")
        self.close_btn.setAccessibleName("Hide")
        self.close_btn.clicked.connect(self.close_clicked.emit)
        ask_row.addWidget(self.close_btn)

        layout.addLayout(ask_row)

        # What the agent says
        self.status_lbl = QLabel(
            "Ready. Ctrl+Shift+Space shows or hides this window, Esc twice stops everything."
        )
        self.status_lbl.setObjectName("Message")
        self.status_lbl.setTextFormat(Qt.TextFormat.PlainText)
        self.status_lbl.setAlignment(Qt.AlignmentFlag.AlignTop | Qt.AlignmentFlag.AlignLeft)
        self.status_lbl.setWordWrap(True)
        self.message_area = QScrollArea()
        self.message_area.setObjectName("MessageArea")
        self.message_area.setFrameShape(QFrame.Shape.NoFrame)
        self.message_area.setWidgetResizable(True)
        self.message_area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.message_area.viewport().setAutoFillBackground(False)
        self.message_area.setWidget(self.status_lbl)
        self.status_lbl.setAutoFillBackground(False)
        layout.addWidget(self.message_area)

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

        # Everything that is not needed for every task
        self.more_panel = QWidget()
        grid = QGridLayout(self.more_panel)
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setSpacing(6)

        info = QHBoxLayout()
        self.provider_badge = QLabel("")
        self.provider_badge.setObjectName("ProviderBadge")
        info.addWidget(self.provider_badge)
        self.target_badge = QLabel("")
        self.target_badge.setObjectName("TargetBadge")
        info.addWidget(self.target_badge)
        info.addStretch(1)
        grid.addLayout(info, 0, 0, 1, 4)

        self.browser_btn = QPushButton("Browser")
        self.browser_btn.setToolTip("Launch / connect CDP Browser Bridge for 100% exact DOM control")
        self.browser_btn.clicked.connect(self.browser_clicked.emit)

        self.tts_btn = QPushButton("Voice: Off")
        self.tts_btn.setToolTip("Toggle Jarvis spoken voice replies")
        self.tts_btn.clicked.connect(self.tts_toggled.emit)

        self.speed_combo = QComboBox()
        self.speed_combo.setToolTip("How fast actions follow each other")
        self.speed_combo.setAccessibleName("Speed")
        for sp in ActionSpeed:
            self.speed_combo.addItem(sp.value.capitalize(), sp.value)
        self.speed_combo.currentIndexChanged.connect(
            lambda _: self.speed_changed.emit(str(self.speed_combo.currentData()))
        )

        self.logs_btn = QPushButton("Log")
        self.logs_btn.setToolTip("Show/hide live agent reasoning & telemetry log")
        self.logs_btn.clicked.connect(self._toggle_log_drawer)

        self.new_btn = QPushButton("Reset")
        self.new_btn.setToolTip("Clear agent step memory & start fresh")
        self.new_btn.clicked.connect(self.new_session_clicked.emit)

        self.clear_btn = QPushButton("Clear marks")
        self.clear_btn.clicked.connect(self.clear_overlay_clicked.emit)

        self.settings_btn = QPushButton("Settings")
        self.settings_btn.clicked.connect(self.settings_clicked.emit)

        self.live_btn = QPushButton("Live")
        self.live_btn.setToolTip(
            "Talk naturally while Aether Pilot watches your screen (Gemini API key required).\n"
            "Your screen and microphone are streamed to Google until you turn it off."
        )
        self.live_btn.clicked.connect(self.live_toggled.emit)

        for i, widget in enumerate((
            self.speed_combo, self.browser_btn, self.tts_btn, self.logs_btn,
            self.new_btn, self.clear_btn, self.settings_btn, self.live_btn,
        )):
            grid.addWidget(widget, 1 + i // 4, i % 4)
        layout.addWidget(self.more_panel)

        # Last, so that Stop stays in one place while the answer above it grows
        self.controls = QWidget()
        controls = QHBoxLayout(self.controls)
        controls.setContentsMargins(0, 0, 0, 0)
        controls.setSpacing(8)

        controls.addStretch(1)

        self.pause_btn = QPushButton("Pause")
        self.pause_btn.clicked.connect(self.pause_toggled.emit)
        controls.addWidget(self.pause_btn)

        self.allow_again_btn = QPushButton("Allow again")
        self.allow_again_btn.setObjectName("ApproveBtn")
        self.allow_again_btn.setVisible(False)
        self.allow_again_btn.clicked.connect(self.allow_again_clicked.emit)
        controls.addWidget(self.allow_again_btn)

        self.stop_btn = QPushButton("Stop (2×Esc)")
        self.stop_btn.setObjectName("StopBtn")
        self.stop_btn.clicked.connect(self.stop_clicked.emit)
        controls.addWidget(self.stop_btn)
        layout.addWidget(self.controls)

        # Never let the layout squeeze a button until its text is cut off
        for button in self.findChildren(QPushButton):
            button.setMinimumWidth(button.sizeHint().width())
        self.setFixedWidth(self.WIDTH)
        self.sync_from_config(config)
        self._refresh()
        self._position_bottom_center()

    def set_remote_mode(self) -> None:
        """An MCP client gives the orders: keep only what the user needs to watch and stop it."""
        self._remote = True
        for widget in (
            self.provider_badge, self.target_badge, self.speed_combo, self.browser_btn,
            self.tts_btn, self.new_btn, self.clear_btn, self.settings_btn,
            self.live_btn, self.mic_btn, self.input_box, self.send_btn,
        ):
            widget.setVisible(False)
        self.title_lbl.setVisible(True)
        self._refresh()
        self._position_bottom_center()

    def _refresh(self) -> None:
        """Show the parts that matter in the current state."""
        active = self._state in (
            AgentState.RUNNING, AgentState.PAUSED, AgentState.WAITING_CONFIRMATION
        )
        more = self.more_btn.isChecked()
        asking = not self.confirm_bar.isHidden()
        self.stop_btn.setVisible(active)
        self.pause_btn.setVisible(active and self._state != AgentState.WAITING_CONFIRMATION)
        self.pause_btn.setText("Resume" if self._state == AgentState.PAUSED else "Pause")
        self.controls.setVisible(
            active or self._live or not self.allow_again_btn.isHidden()
        )
        self.more_panel.setVisible(more)
        # Hiding the window must not hide that it is working or listening
        self.close_btn.setVisible(not (active or self._live or self._recording or self._remote))
        self.message_area.setVisible(not asking and bool(self.status_lbl.text()))
        if not self._remote:
            follow_up = "Ask a follow-up..." if self._asked_before else "Tell Aether Pilot what to do..."
            self.input_box.setPlaceholderText(_PLACEHOLDERS.get(self._state, follow_up))
        orb = orb_pixmap(_STATE_COLORS[self._state], 104)
        orb.setDevicePixelRatio(4)
        self.orb.setPixmap(orb)
        self._fit_height()

    def _position_bottom_center(self) -> None:
        screen = QApplication.primaryScreen()
        if screen is None:
            return
        geo = screen.availableGeometry()
        self._fit_height()
        self.move(geo.left() + (geo.width() - self.width()) // 2, geo.bottom() - self.height() - 28)
        self._keep_place()

    def _toggle_log_drawer(self) -> None:
        self.log_drawer.setVisible(self.log_drawer.isHidden())
        self._fit_height()

    def append_log(self, line: str) -> None:
        self.log_drawer.appendPlainText(line)

    def clear_log(self) -> None:
        self.log_drawer.clear()

    def _on_submit(self) -> None:
        text = self.input_box.text().strip()
        if text:
            self.input_box.clear()
            self._asked_before = True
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
        self._recording = active
        self._restyle(self.mic_btn, "MicActive" if active else "", "Listening..." if active else "Mic")
        self._refresh()

    def set_live_active(self, active: bool, mic_muted: bool = False) -> None:
        """While live, the Mic button mutes and unmutes instead of recording a command."""
        if active != self._live:  # what ends it must not be behind the menu
            self._live = active
            if active:
                self.controls.layout().insertWidget(0, self.live_btn)
            else:
                self.more_panel.layout().addWidget(self.live_btn, 2, 3)
        self._restyle(self.live_btn, "LiveActive" if active else "", "End Live" if active else "Live")
        if active:
            self._restyle(self.mic_btn, "" if mic_muted else "MicActive", "Unmute" if mic_muted else "Mute")
            self._refresh()
        else:
            self.set_mic_active(False)

    def set_status(self, message: str, state: AgentState | None = None) -> None:
        self.status_lbl.setText(message)
        self.message_area.verticalScrollBar().setValue(0)
        if state is not None:
            self._state = state
            if state != AgentState.WAITING_CONFIRMATION and not self.confirm_bar.isHidden():
                self._hide_confirmation()  # answered, or replaced by a new instruction
        self._refresh()

    def set_allow_again(self, offered: bool) -> None:
        self.allow_again_btn.setVisible(offered)
        self._refresh()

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
        self.confirm_bar.setVisible(True)
        self._refresh()
        if text:
            self._fit_confirm_text()
            self._fit_height()
        self.raise_()  # a window opened since may cover the Allow button

    def open(self) -> None:
        """Show the window and give it the keyboard, because the user asked for it."""
        self.show()
        self.raise_()
        self.activateWindow()
        self.input_box.setFocus()

    def _hide_confirmation(self) -> None:
        self.confirm_bar.setVisible(False)
        self._refresh()

    def _fit_height(self) -> None:
        """Fit the content. The edge nearest to the screen's border stays where it is."""
        screen = self.screen()
        area = screen.availableGeometry() if screen is not None else None
        margins = self.card.layout().contentsMargins()
        outer = self.layout().contentsMargins()
        width = self.width() - margins.left() - margins.right() - outer.left() - outer.right()
        wanted = self.status_lbl.heightForWidth(width)
        if wanted > self.MAX_MESSAGE_HEIGHT:  # the scroll bar takes some of the width
            wanted = self.MAX_MESSAGE_HEIGHT
        elif self._state == AgentState.RUNNING:
            # Shrinking and growing at every step would be restless
            wanted = max(wanted, min(self.message_area.height(), self.MAX_MESSAGE_HEIGHT))
        self.message_area.setFixedHeight(wanted)

        for layout in (
            self.confirm_bar.layout(), self.more_panel.layout(), self.controls.layout(),
            self.card.layout(), self.layout(),
        ):
            layout.invalidate()
            layout.activate()
        self.adjustSize()
        if area is not None:
            top = self._anchor - self.height() if self._grows_up else self._anchor
            top = max(area.top(), min(top, area.bottom() + 1 - self.height()))
            self._placed = QPoint(self.x(), top)
            self.move(self._placed)

    def _keep_place(self) -> None:
        """Remember where the window was put, before Qt grows it for new content."""
        screen = self.screen()
        if screen is not None and self.pos() != self._placed:
            self._grows_up = self.y() + self.height() // 2 > screen.availableGeometry().center().y()
            self._anchor = self.y() + self.height() if self._grows_up else self.y()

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
        if event.type() == QEvent.Type.Move:
            self._keep_place()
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
