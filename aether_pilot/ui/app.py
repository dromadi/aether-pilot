"""Desktop application controller bridging PySide6 UI, System Tray, asyncio agent, voice, and global hotkeys."""

from __future__ import annotations

import asyncio
import concurrent.futures
import sys
import threading
import time
from typing import Optional

from PySide6.QtCore import QObject, Qt, QTimer, Signal
from PySide6.QtGui import QAction, QIcon
from PySide6.QtWidgets import QApplication, QDialog, QMenu, QSystemTrayIcon

from aether_pilot.accessibility import warm_up_accessibility
from aether_pilot.actions import AnnotateAction, PilotAction
from aether_pilot.agent import AetherAgent, AgentEvent, AgentState, EventKind
from aether_pilot.config import UNREADABLE_CONFIG_NAME, ActionSpeed, AetherConfig, TTSBackend
from aether_pilot.executor import ActionExecutor
from aether_pilot.mcp_server import McpServer, RemoteControl
from aether_pilot.safety import DoubleEscDetector
from aether_pilot.screen import MonitorBounds
from aether_pilot.ui.hud import FloatingHUD, orb_pixmap
from aether_pilot.ui.onboarding import OnboardingWizard
from aether_pilot.ui.overlay import ScreenOverlay
from aether_pilot.ui.settings_dialog import SettingsDialog
from aether_pilot.ui.window_watch import visible_window_rects
from aether_pilot.voice import LiveAudio, VoiceError, VoiceRecorder, transcribe_audio


class _QtBridge(QObject):
    """Thread-safe signal bridge from background asyncio/pynput threads to Qt main thread."""

    agent_event = Signal(object)
    click_visual = Signal(int, int, str)
    drag_visual = Signal(int, int, int, int, str)
    annotate_visual = Signal(object, object)
    clear_visual = Signal()
    confirm_requested = Signal(str)
    voice_transcribed = Signal(str)
    voice_failed = Signal(str)
    speech_ended = Signal()
    live_ended = Signal()
    toggle_hud = Signal()
    emergency_stop = Signal()
    remote_activity = Signal()
    remote_closed = Signal()
    windows_asked = Signal(object)


def _create_orb_icon() -> QIcon:
    return QIcon(orb_pixmap("#38BDF8", 64))


class AetherDesktopApp:
    """Main desktop application lifecycle manager with System Tray & clean shutdown."""

    def __init__(
        self,
        config: Optional[AetherConfig] = None,
        live_mode: bool = False,
        force_onboarding: bool = False,
        mcp_server: Optional[McpServer] = None,
    ) -> None:
        self.config = config or AetherConfig.load()
        self.live_mode = live_mode
        self.force_onboarding = force_onboarding
        self.qt_app = QApplication.instance() or QApplication(sys.argv)
        self.qt_app.setQuitOnLastWindowClosed(False)
        self.icon = _create_orb_icon()
        self.qt_app.setWindowIcon(self.icon)
        self.bridge = _QtBridge()

        self.overlay = ScreenOverlay()
        self.hud = FloatingHUD(self.config)
        self.voice = VoiceRecorder()
        self.double_esc = DoubleEscDetector(window_seconds=self.config.double_esc_window_seconds)
        self.tray: Optional[QSystemTrayIcon] = None
        self._hotkey_listeners: list = []

        # Dedicated asyncio loop thread for non-blocking AI calls
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._loop_thread.start()

        self._active_future: Optional[asyncio.Future] = None
        self._confirm_future: Optional[asyncio.Future] = None
        self._stop_count = 0  # lets Stop also cancel a run that has not begun yet
        self._live_active = False
        self._told_where = False
        self._dialog: Optional[QDialog] = None  # the open Settings or Setup Wizard

        executor = ActionExecutor(
            config=self.config,
            on_click_visual=lambda x, y, lbl: self.bridge.click_visual.emit(x, y, lbl),
            on_drag_visual=lambda sx, sy, ex, ey, lbl: self.bridge.drag_visual.emit(
                sx, sy, ex, ey, lbl
            ),
            on_annotate=lambda act, mon: self.bridge.annotate_visual.emit(act, mon),
            on_clear_annotations=lambda: self.bridge.clear_visual.emit(),
        )
        self.agent = AetherAgent(
            config=self.config,
            executor=executor,
            on_event=lambda ev: self.bridge.agent_event.emit(ev),
            on_confirm=self._request_confirmation_async,
        )

        self.agent.screen.own_window = lambda: self.hud.screen_area
        self.agent.screen.own_marks = lambda: self.overlay.active_marks

        self.remote: Optional[RemoteControl] = None  # set when an MCP client gives the orders
        if mcp_server is not None:
            self.remote = RemoteControl(self.agent, self.bridge.remote_activity.emit)
            self.hud.set_remote_mode()
            self._rest_timer = QTimer()
            self._rest_timer.setSingleShot(True)
            self._rest_timer.setInterval(20_000)
            self._rest_timer.timeout.connect(self._on_remote_quiet)

        self.agent.own_windows.ask_ui = self._ask_where_windows_are
        self._window_note_timer = QTimer()  # another running copy must not press our buttons
        self._window_note_timer.setInterval(500)
        self._window_note_timer.timeout.connect(
            lambda: self.agent.own_windows.note(visible_window_rects())
        )
        self._window_note_timer.start()

        self._connect_signals()
        if mcp_server is not None and self.remote is not None:
            mcp_server.attach(self.remote, self._loop, self.bridge.remote_closed.emit)
        self._setup_system_tray()
        self._start_global_hotkeys()
        self.qt_app.aboutToQuit.connect(self.shutdown)

    def _connect_signals(self) -> None:
        # Bridge -> UI
        self.bridge.agent_event.connect(self._on_agent_event)
        self.bridge.click_visual.connect(self.overlay.add_click_ripple)
        self.bridge.drag_visual.connect(self.overlay.add_drag_trail)
        self.bridge.annotate_visual.connect(self._on_annotate)
        self.bridge.clear_visual.connect(self.overlay.clear_annotations)
        self.bridge.confirm_requested.connect(self.hud.show_confirmation)
        self.bridge.voice_transcribed.connect(self._on_command_submitted)
        self.bridge.voice_failed.connect(lambda err: self.hud.set_status(f"Voice error: {err}"))
        self.bridge.speech_ended.connect(lambda: self._finish_recording(automatic=True))
        self.bridge.live_ended.connect(lambda: self.hud.set_live_active(False))
        self.bridge.toggle_hud.connect(self._toggle_hud_visibility)
        self.bridge.emergency_stop.connect(self._on_double_esc)
        self.bridge.remote_activity.connect(self._on_remote_activity)
        self.bridge.windows_asked.connect(self._tell_where_windows_are)
        # Queued: quitting only works once the event loop runs
        self.bridge.remote_closed.connect(self.qt_app.quit, Qt.ConnectionType.QueuedConnection)

        # HUD -> App
        self.hud.command_submitted.connect(self._on_command_submitted)
        self.hud.mic_toggled.connect(self._on_mic_toggled)
        self.hud.live_toggled.connect(self._on_live_toggled)
        self.hud.tts_toggled.connect(self._on_tts_toggled)
        self.hud.browser_clicked.connect(self._on_launch_browser_clicked)
        self.hud.new_session_clicked.connect(self._on_new_session)
        self.hud.stop_clicked.connect(self._on_emergency_stop)
        self.hud.pause_toggled.connect(self._on_pause_toggled)
        self.hud.clear_overlay_clicked.connect(self.overlay.clear_annotations)
        self.hud.settings_clicked.connect(self._open_settings)
        self.hud.close_clicked.connect(self._on_close_clicked)
        self.hud.speed_changed.connect(self._on_speed_changed)
        self.hud.confirm_responded.connect(self._on_confirm_responded)
        self.hud.allow_again_clicked.connect(self._on_allow_again)

    def _setup_system_tray(self) -> None:
        if not QSystemTrayIcon.isSystemTrayAvailable():
            return
        tray = QSystemTrayIcon(self.icon, self.qt_app)
        tray.setToolTip("Aether Pilot")

        menu = QMenu()
        toggle_act = QAction("Show / Hide HUD", menu)
        toggle_act.triggered.connect(self._toggle_hud_visibility)
        menu.addAction(toggle_act)

        browser_act = QAction("Launch CDP Browser", menu)
        browser_act.triggered.connect(self._on_launch_browser_clicked)
        menu.addAction(browser_act)

        clear_act = QAction("Clear Screen Marks", menu)
        clear_act.triggered.connect(self.overlay.clear_annotations)
        menu.addAction(clear_act)

        if self.remote is None:  # a second process must not overwrite the main app's settings
            wizard_act = QAction("Setup Wizard...", menu)
            wizard_act.triggered.connect(self._open_onboarding)
            menu.addAction(wizard_act)

            settings_act = QAction("Settings...", menu)
            settings_act.triggered.connect(self._open_settings)
            menu.addAction(settings_act)

        stop_act = QAction("Emergency Stop (2×Esc)", menu)
        stop_act.triggered.connect(self._on_emergency_stop)
        menu.addAction(stop_act)

        menu.addSeparator()
        quit_act = QAction("Quit Aether Pilot", menu)
        quit_act.triggered.connect(self.qt_app.quit)
        menu.addAction(quit_act)

        tray.setContextMenu(menu)
        tray.activated.connect(
            lambda reason: self._toggle_hud_visibility()
            if reason == QSystemTrayIcon.ActivationReason.Trigger
            else None
        )
        tray.show()
        self.tray = tray

    def _start_global_hotkeys(self) -> None:
        try:
            from pynput import keyboard
        except Exception:
            self.hud.append_log("Pressing Esc twice does not work on this system. Use the Stop button.")
            return

        def on_press(key):
            if key != keyboard.Key.esc:
                return
            if time.monotonic() - self.agent.executor.last_escape_at < 0.3:
                return  # pressed by the agent (e.g. closing a menu), not by the user
            if self.double_esc.register_esc():
                self.bridge.emergency_stop.emit()

        try:
            listener = keyboard.Listener(on_press=on_press)
            listener.daemon = True
            listener.start()
            self._hotkey_listeners.append(listener)
        except Exception:
            pass

        if self.remote is not None:
            return  # the shortcut belongs to the main app, which may be running too
        try:
            hotkeys = keyboard.GlobalHotKeys(
                {self.config.toggle_hotkey: lambda: self.bridge.toggle_hud.emit()}
            )
            hotkeys.daemon = True
            hotkeys.start()
            self._hotkey_listeners.append(hotkeys)
        except Exception:
            pass

    def _on_annotate(self, action: AnnotateAction, monitor: MonitorBounds) -> None:
        if self.config.show_overlay_annotations:
            self.overlay.add_annotation(action, monitor)

    def _on_agent_event(self, event: AgentEvent) -> None:
        latency = event.metadata.get("latency_ms")
        lat_str = f" · {latency}ms" if latency else ""
        prefix = f"[Step {event.step}{lat_str}] " if event.step > 0 else ""

        if event.state != AgentState.WAITING_CONFIRMATION:
            self.overlay.clear_pending_target()
        elif event.kind == EventKind.CONFIRM_REQUEST and "preview_x" in event.metadata:
            self.overlay.set_pending_target(
                int(event.metadata["preview_x"]),
                int(event.metadata["preview_y"]),
                str(event.metadata.get("preview_label", "")),
            )

        log_line = f"{prefix}[{event.kind.value}] {event.message}"
        self.hud.append_log(log_line)

        if event.kind == EventKind.ASK_USER:
            self.hud.show()
        if event.kind == EventKind.ERROR:
            self.hud.set_status(f"Error: {event.message}", event.state)
        else:
            # The rest of a question is the text it is about, which the HUD shows in full
            shown = event.message.split("\n", 1)[0] if event.kind == EventKind.CONFIRM_REQUEST else event.message
            self.hud.set_status(shown, event.state)  # step and timing are in the log

        if self.remote is not None:
            stopped = self.remote.is_stopped
            self.hud.set_allow_again(stopped)
            if stopped:
                self.hud.set_status(f"Stopped. {self.remote.client_name} can do nothing until you allow it.")
            elif event.state == AgentState.IDLE:
                self.hud.hide()

    # --- MCP mode ---

    def _on_remote_activity(self) -> None:
        self._rest_timer.start()
        if not self.hud.isVisible():
            self.hud.title_lbl.setText(f"Aether Pilot · {self.remote.client_name}")
            self.hud.show()

    def _on_remote_quiet(self) -> None:
        if self.remote.is_busy:
            self._rest_timer.start()
        else:
            self._loop.call_soon_threadsafe(self.remote.rest)

    def _on_allow_again(self) -> None:
        asyncio.run_coroutine_threadsafe(self.remote.allow_again(), self._loop)

    def _on_double_esc(self) -> None:
        if self.remote is not None and self.agent.state == AgentState.IDLE:
            return  # nothing to stop; Esc was meant for another program
        self._on_emergency_stop()

    def _ask_where_windows_are(self) -> concurrent.futures.Future:
        """Called by the agent's thread; widgets may only be read from the UI thread."""
        answer: concurrent.futures.Future = concurrent.futures.Future()
        self.bridge.windows_asked.emit(answer)
        return answer

    def _tell_where_windows_are(self, answer: concurrent.futures.Future) -> None:
        if answer.set_running_or_notify_cancel():
            answer.set_result(visible_window_rects())

    async def _request_confirmation_async(self, action: PilotAction, reason: str) -> bool:
        fut: asyncio.Future = self._loop.create_future()
        self._confirm_future = fut
        self.bridge.confirm_requested.emit(reason)
        try:
            return bool(await fut)
        finally:
            self._confirm_future = None

    def _on_confirm_responded(self, allowed: bool) -> None:
        self.overlay.clear_pending_target()
        if self._confirm_future is not None and not self._confirm_future.done():
            self._loop.call_soon_threadsafe(self._confirm_future.set_result, allowed)

    def _on_command_submitted(self, text: str) -> None:
        # If agent is currently running/paused, treat as live mid-task steering!
        previous = self._active_future
        if previous is not None and previous.done():
            previous = None
        if previous is not None and not self.agent.stop_requested:
            self.agent.steer(text)
            return

        if self.config.requires_api_key() and not self.config.active_api_key():
            self.hud.set_status(
                f"No API key configured for '{self.config.provider.value}'. Open Settings to add one."
            )
            self._open_settings()
            return

        self.hud.append_log(f"\n>>> Goal: {text}")
        self._active_future = asyncio.run_coroutine_threadsafe(
            self._run_agent_safe(text, self._stop_count, previous),
            self._loop,
        )

    async def _run_agent_safe(
        self, goal: str, stop_count: int, previous: Optional[concurrent.futures.Future] = None
    ) -> None:
        if previous is not None:  # a stopped task is still finishing its last action
            await asyncio.wait({asyncio.wrap_future(previous)})
        if stop_count != self._stop_count:
            return
        try:
            await self.agent.run(goal)
        except Exception as exc:
            self.bridge.agent_event.emit(
                AgentEvent(kind=EventKind.ERROR, message=str(exc), state=AgentState.IDLE)
            )

    def _on_live_toggled(self) -> None:
        if self.agent.live is not None or self._live_active:
            self._stop_count += 1
            self.agent.stop("Live session ended.")
            return
        if self._active_future is not None and not self._active_future.done():
            self.hud.set_status("Stop the current task before starting Live.")
            return
        if not self.config.gemini_api_key.strip():
            self.hud.set_status("Live needs a Gemini API key. Open Settings to add one.")
            self._open_settings()
            return
        if self.voice.is_recording:
            self.voice.stop()
        self.hud.set_live_active(True)
        self._live_active = True
        self._active_future = asyncio.run_coroutine_threadsafe(
            self._run_live_safe(self._stop_count), self._loop
        )

    async def _run_live_safe(self, stop_count: int) -> None:
        try:
            if stop_count != self._stop_count:
                return
            await self.agent.run_live(
                audio_factory=lambda on_chunk: LiveAudio(
                    on_chunk, headphones=self.config.live_headphones
                )
            )
        except Exception:
            pass  # run_live has already reported it
        finally:
            self._live_active = False
            self.bridge.live_ended.emit()

    def _on_mic_toggled(self) -> None:
        live = self.agent.live
        if live is not None:
            live.mic_muted = not live.mic_muted
            self.hud.set_live_active(True, mic_muted=live.mic_muted)
        elif self.voice.is_recording:
            self._finish_recording()
        else:
            try:
                self.agent.speaker.stop()  # Stop Jarvis TTS before listening to user
                self.voice.start(on_silence=self.bridge.speech_ended.emit)
                self.hud.set_mic_active(True)
                self.hud.set_status("Listening... your command is sent when you stop talking.")
            except VoiceError as exc:
                self.hud.set_status(str(exc))

    def _finish_recording(self, automatic: bool = False) -> None:
        if not self.voice.is_recording:
            return  # stopped by hand just before the silence was noticed
        wav = self.voice.stop()
        self.hud.set_mic_active(False)
        if automatic and not self.voice.heard_speech:
            # Speech models invent words for silence, which would then run as a command
            self.hud.set_status("No speech detected.")
            return
        self.hud.set_status("Transcribing voice command...")
        asyncio.run_coroutine_threadsafe(
            self._transcribe_and_dispatch(wav, self._stop_count), self._loop
        )

    async def _transcribe_and_dispatch(self, wav: bytes, stop_count: int) -> None:
        try:
            transcript = await transcribe_audio(wav, self.config)
            if stop_count != self._stop_count:
                return  # Stop was pressed after these words were spoken
            if transcript:
                self.bridge.voice_transcribed.emit(transcript)
            else:
                self.bridge.voice_failed.emit("No speech detected.")
        except Exception as exc:
            self.bridge.voice_failed.emit(str(exc))

    def _on_tts_toggled(self) -> None:
        self.config.tts_backend = (
            TTSBackend.SYSTEM if self.config.tts_backend == TTSBackend.OFF else TTSBackend.OFF
        )
        self.config.save()
        self.agent.speaker.reload_config(self.config)
        self.hud.sync_from_config(self.config)

    def _on_launch_browser_clicked(self) -> None:
        self.hud.set_status(f"Launching / connecting CDP Browser on port {self.config.cdp_port}...")
        asyncio.run_coroutine_threadsafe(self._launch_browser_async(), self._loop)

    async def _launch_browser_async(self) -> None:
        try:
            await self.agent.browser_bridge.launch_browser(start_url="https://www.google.com")
            self.bridge.agent_event.emit(
                AgentEvent(
                    kind=EventKind.STATE,
                    message=f"CDP Browser connected on port {self.config.cdp_port} (100% exact DOM control ready).",
                    state=self.agent.state,
                )
            )
        except Exception as exc:
            self.bridge.agent_event.emit(
                AgentEvent(kind=EventKind.ERROR, message=str(exc), state=self.agent.state)
            )

    def _on_new_session(self) -> None:
        self.agent.clear_memory()
        self.overlay.clear_annotations()
        self.hud.clear_log()
        self.hud.set_status("Session memory cleared — ready for a new goal.")

    def _on_pause_toggled(self) -> None:
        if self.agent.state == AgentState.PAUSED:
            self.agent.resume()
        else:
            self.agent.pause()

    def _on_emergency_stop(self) -> None:
        self._stop_count += 1
        if self.voice.is_recording:
            self.voice.stop()
            self.hud.set_mic_active(False)
        self._on_confirm_responded(False)
        self.agent.stop("Emergency stop triggered.")

    def _on_speed_changed(self, speed_val: str) -> None:
        self.config.action_speed = ActionSpeed(speed_val)
        self.config.save()

    def _open_onboarding(self) -> None:
        self._edit_config(OnboardingWizard, "Setup complete")

    def _open_settings(self) -> None:
        self._edit_config(SettingsDialog, "Saved settings")

    def _edit_config(self, dialog: type[QDialog], done: str) -> None:
        if self._dialog is not None:
            # Two at once would each save the settings as they were when it was opened
            self._dialog.raise_()
            self._dialog.activateWindow()
            return
        self._dialog = dlg = dialog(self.config, parent=self.hud)
        try:
            accepted = dlg.exec()
        finally:
            self._dialog = None
        if accepted:
            self.config = dlg.result_config()
            self.config.save()
            self.double_esc.window_seconds = self.config.double_esc_window_seconds
            self.agent.reload_config(self.config)
            self.hud.sync_from_config(self.config)
            self.hud.set_status(f"{done} ({self.config.provider.value} · {self.config.model}).")

    def _toggle_hud_visibility(self) -> None:
        if self.hud.isVisible():
            self.hud.hide()
        else:
            self.hud.open()

    def _on_close_clicked(self) -> None:
        if self.tray is None:
            self.qt_app.quit()  # there would be no way to bring the window back
            return
        self.hud.hide()
        if not self._told_where:
            self._told_where = True
            self.tray.showMessage(
                "Aether Pilot is still running",
                "Click its icon near the clock to open it again, or right-click it to quit.",
                self.icon,
            )

    def shutdown(self) -> None:
        """Cleanly stop recording, hotkey listeners, MCP servers, HTTP clients, and event loop."""
        if self.voice.is_recording:
            self.voice.stop()
        for listener in self._hotkey_listeners:
            try:
                listener.stop()
            except Exception:
                pass
        self._hotkey_listeners.clear()
        self._window_note_timer.stop()
        self.agent.own_windows.forget()

        self._on_confirm_responded(False)
        self.agent.stop("Shutting down.")
        if self._loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self.agent.close(), self._loop)
            try:
                fut.result(timeout=4.0)
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)

    def run(self) -> int:
        warm_up_accessibility()
        self.overlay.show()
        if self.remote is not None:
            return self.qt_app.exec()  # the window appears when the client does something
        self.hud.open()
        if self.config._was_unreadable:
            note = f"Your settings file has a mistake in it. It was kept as {UNREADABLE_CONFIG_NAME}."
            self.hud.append_log(note)
            self.hud.set_status(note)
        if self.force_onboarding or self.config.needs_onboarding():
            QTimer.singleShot(150, self._open_onboarding)
        elif self.live_mode:
            QTimer.singleShot(150, self._on_live_toggled)
        return self.qt_app.exec()
