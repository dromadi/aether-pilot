"""The small window: what is always visible, what is behind the menu, and where it stays."""

from __future__ import annotations

import pytest

pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)

from PySide6.QtWidgets import QApplication, QLabel  # noqa: E402

from aether_pilot.agent import AgentEvent, AgentState, EventKind  # noqa: E402
from aether_pilot.config import AetherConfig  # noqa: E402


@pytest.fixture
def card(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    from aether_pilot.ui.hud import FloatingHUD

    app = QApplication.instance() or QApplication([])
    window = FloatingHUD(AetherConfig())
    window.show()
    app.processEvents()
    yield window
    window.close()


def test_the_window_is_small_and_the_rest_is_behind_one_button(card):
    assert card.width() <= 480 and card.height() <= 160
    rest = (card.settings_btn, card.browser_btn, card.live_btn, card.logs_btn, card.speed_combo)
    assert not any(widget.isVisible() for widget in rest)
    card.more_btn.click()
    assert all(widget.isVisible() for widget in rest)


@pytest.mark.parametrize("state", [AgentState.RUNNING, AgentState.PAUSED, AgentState.WAITING_CONFIRMATION])
def test_stop_is_visible_while_it_works_and_the_window_cannot_be_closed(card, state):
    card.set_status("Working. " * 200, state)
    assert card.stop_btn.isVisible() and not card.close_btn.isVisible()
    assert card.rect().contains(card.stop_btn.mapTo(card, card.stop_btn.rect().bottomRight()))
    card.set_status("Done.", AgentState.IDLE)
    assert not card.stop_btn.isVisible() and card.close_btn.isVisible()


def test_live_and_the_microphone_cannot_be_hidden_while_they_listen(card):
    card.set_mic_active(True)
    assert not card.close_btn.isVisible()
    card.set_mic_active(False)
    card.set_live_active(True)
    assert card.live_btn.isVisible() and card.mic_btn.isVisible() and not card.close_btn.isVisible()
    card.set_live_active(False)
    assert not card.live_btn.isVisible() and card.close_btn.isVisible()


def test_answers_are_shown_whole_as_plain_text(card):
    card.set_status("<b>Which</b> icons?", AgentState.WAITING_USER)
    assert card.findChild(QLabel, "Message").text() == "<b>Which</b> icons?"
    assert card.message_area.verticalScrollBar().maximum() == 0
    card.set_status("A long answer. " * 200, AgentState.IDLE)
    QApplication.processEvents()
    assert card.message_area.verticalScrollBar().maximum() > 0
    area = card.screen().availableGeometry()
    assert area.contains(card.geometry())


def test_the_edge_near_the_border_stays_in_place(card):
    bottom = card.geometry().bottom()
    card.set_status("Several lines. " * 20, AgentState.IDLE)
    assert card.geometry().bottom() == bottom
    card.move(10, 5)  # the user dragged it to the top
    card.set_status("Short.", AgentState.IDLE)
    assert card.y() == 5
    card.set_status("Several lines. " * 20, AgentState.IDLE)
    assert card.y() == 5


def test_an_mcp_client_leaves_only_watching_and_stopping(card):
    card.set_remote_mode()
    card.set_status("Typing", AgentState.RUNNING)
    card.more_btn.click()
    assert card.title_lbl.isVisible() and card.stop_btn.isVisible() and card.logs_btn.isVisible()
    for widget in (card.input_box, card.mic_btn, card.live_btn, card.settings_btn, card.close_btn):
        assert not widget.isVisible()


def test_closing_keeps_a_way_back(card, monkeypatch, tmp_path):
    from aether_pilot.ui import app as module

    monkeypatch.setattr(module.AetherDesktopApp, "_start_global_hotkeys", lambda self: None)
    monkeypatch.setattr(module.AetherDesktopApp, "_setup_system_tray", lambda self: None)
    app = module.AetherDesktopApp(AetherConfig(provider="ollama", enable_audit_log=False))
    quits, notes = [], []
    app.qt_app = type("Qt", (), {"quit": lambda self: quits.append(1)})()
    try:
        app.hud.show()
        app.hud.close_btn.click()
        assert quits == [1]  # no icon near the clock, so a hidden window would be lost
        app.tray = type("Tray", (), {"showMessage": lambda self, *a: notes.append(a)})()
        for _ in range(2):
            app.hud.show()
            app.hud.close_btn.click()
            assert not app.hud.isVisible()
        assert quits == [1] and len(notes) == 1
        app._on_agent_event(AgentEvent(EventKind.DONE, "Icons sorted.", step=3, state=AgentState.IDLE))
        assert app.hud.status_lbl.text() == "Icons sorted."
        assert "[Step 3]" in app.hud.log_drawer.toPlainText()
    finally:
        app.tray = None
        app.shutdown()
