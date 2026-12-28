"""Desktop application controller bridging PySide6 UI, asyncio agent, voice, and global hotkeys."""

from __future__ import annotations

import asyncio
import sys
import threading
from typing import Optional

from PySide6.QtCore import QObject, Signal
from PySide6.QtWidgets import QApplication

from aether_pilot.actions import AnnotateAction, PilotAction
from aether_pilot.agent import AetherAgent, AgentEvent, AgentState, EventKind
from aether_pilot.config import ActionSpeed, AetherConfig
from aether_pilot.executor import ActionExecutor
from aether_pilot.safety import DoubleEscDetector
from aether_pilot.screen import MonitorBounds
from aether_pilot.ui.hud import FloatingHUD
from aether_pilot.ui.overlay import ScreenOverlay
from aether_pilot.ui.settings_dialog import SettingsDialog
from aether_pilot.voice import VoiceError, VoiceRecorder, transcribe_audio


class _QtBridge(QObject):
    """Thread-safe signal bridge from background asyncio/pynput threads to Qt main thread."""

    agent_event = Signal(object)
    click_visual = Signal(int, int, str)
    annotate_visual = Signal(object, object)
    clear_visual = Signal()
    confirm_requested = Signal(str)
    voice_transcribed = Signal(str)
    voice_failed = Signal(str)
    toggle_hud = Signal()
    emergency_stop = Signal()


class AetherDesktopApp:
    """Main desktop application lifecycle manager."""

    def __init__(self, config: Optional[AetherConfig] = None) -> None:
        self.config = config or AetherConfig.load()
        self.qt_app = QApplication.instance() or QApplication(sys.argv)
        self.bridge = _QtBridge()

        self.overlay = ScreenOverlay()
        self.hud = FloatingHUD(self.config)
        self.voice = VoiceRecorder()
        self.double_esc = DoubleEscDetector(window_seconds=self.config.double_esc_window_seconds)

        # Dedicated asyncio loop thread for non-blocking AI calls
        self._loop = asyncio.new_event_loop()
        self._loop_thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._loop_thread.start()

        self._active_future: Optional[asyncio.Future] = None
        self._confirm_future: Optional[asyncio.Future] = None

        executor = ActionExecutor(
            config=self.config,
            on_click_visual=lambda x, y, lbl: self.bridge.click_visual.emit(x, y, lbl),
            on_annotate=lambda act, mon: self.bridge.annotate_visual.emit(act, mon),
            on_clear_annotations=lambda: self.bridge.clear_visual.emit(),
        )
        self.agent = AetherAgent(
            config=self.config,
            executor=executor,
            on_event=lambda ev: self.bridge.agent_event.emit(ev),
            on_confirm=self._request_confirmation_async,
        )

        self._connect_signals()
        self._start_global_hotkeys()

    def _connect_signals(self) -> None:
        # Bridge -> UI
        self.bridge.agent_event.connect(self._on_agent_event)
        self.bridge.click_visual.connect(self.overlay.add_click_ripple)
        self.bridge.annotate_visual.connect(self._on_annotate)
        self.bridge.clear_visual.connect(self.overlay.clear_annotations)
        self.bridge.confirm_requested.connect(self.hud.show_confirmation)
        self.bridge.voice_transcribed.connect(self._on_command_submitted)
        self.bridge.voice_failed.connect(lambda err: self.hud.set_status(f"Voice error: {err}"))
        self.bridge.toggle_hud.connect(self._toggle_hud_visibility)
        self.bridge.emergency_stop.connect(self._on_emergency_stop)

        # HUD -> App
        self.hud.command_submitted.connect(self._on_command_submitted)
        self.hud.mic_toggled.connect(self._on_mic_toggled)
        self.hud.stop_clicked.connect(self._on_emergency_stop)
        self.hud.pause_toggled.connect(self._on_pause_toggled)
        self.hud.clear_overlay_clicked.connect(self.overlay.clear_annotations)
        self.hud.settings_clicked.connect(self._open_settings)
        self.hud.speed_changed.connect(self._on_speed_changed)
        self.hud.confirm_responded.connect(self._on_confirm_responded)

    def _start_global_hotkeys(self) -> None:
        try:
            from pynput import keyboard
        except Exception:
            return

        def on_press(key):
            if key == keyboard.Key.esc and self.double_esc.register_esc():
                self.bridge.emergency_stop.emit()

        listener = keyboard.Listener(on_press=on_press)
        listener.daemon = True
        listener.start()

        try:
            hotkeys = keyboard.GlobalHotKeys(
                {self.config.toggle_hotkey: lambda: self.bridge.toggle_hud.emit()}
            )
            hotkeys.daemon = True
            hotkeys.start()
        except Exception:
            pass

    def _on_annotate(self, action: AnnotateAction, monitor: MonitorBounds) -> None:
        if self.config.show_overlay_annotations:
            self.overlay.add_annotation(action, monitor)

    def _on_agent_event(self, event: AgentEvent) -> None:
        prefix = f"[Step {event.step}] " if event.step > 0 else ""
        if event.kind == EventKind.CONFIRM_REQUEST and "preview_x" in event.metadata:
            self.overlay.set_pending_target(
                int(event.metadata["preview_x"]),
                int(event.metadata["preview_y"]),
                str(event.metadata.get("preview_label", "")),
            )
        if event.kind == EventKind.ERROR:
            self.hud.set_status(f"Error: {event.message}", event.state)
        else:
            self.hud.set_status(f"{prefix}{event.message}", event.state)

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
        if self._active_future is not None and not self._active_future.done():
            self.agent.steer(text)
            return

        if self.config.requires_api_key() and not self.config.active_api_key():
            self.hud.set_status(
                f"No API key configured for '{self.config.provider.value}'. Open Settings to add one."
            )
            self._open_settings()
            return

        self._active_future = asyncio.run_coroutine_threadsafe(
            self._run_agent_safe(text),
            self._loop,
        )

    async def _run_agent_safe(self, goal: str) -> None:
        try:
            await self.agent.run(goal)
        except Exception as exc:
            self.bridge.agent_event.emit(
                AgentEvent(kind=EventKind.ERROR, message=str(exc), state=AgentState.IDLE)
            )

    def _on_mic_toggled(self) -> None:
        if not self.voice.is_recording:
            try:
                self.voice.start()
                self.hud.set_mic_active(True)
                self.hud.set_status("Listening... click Mic again to send voice command.")
            except VoiceError as exc:
                self.hud.set_status(str(exc))
        else:
            wav = self.voice.stop()
            self.hud.set_mic_active(False)
            self.hud.set_status("Transcribing voice command...")
            asyncio.run_coroutine_threadsafe(self._transcribe_and_dispatch(wav), self._loop)

    async def _transcribe_and_dispatch(self, wav: bytes) -> None:
        try:
            transcript = await transcribe_audio(wav, self.config)
            if transcript:
                self.bridge.voice_transcribed.emit(transcript)
            else:
                self.bridge.voice_failed.emit("No speech detected.")
        except Exception as exc:
            self.bridge.voice_failed.emit(str(exc))

    def _on_pause_toggled(self) -> None:
        if self.agent.state == AgentState.PAUSED:
            self.agent.resume()
        else:
            self.agent.pause()

    def _on_emergency_stop(self) -> None:
        self._on_confirm_responded(False)
        self.agent.stop("Emergency stop triggered.")

    def _on_speed_changed(self, speed_val: str) -> None:
        self.config.action_speed = ActionSpeed(speed_val)
        self.config.save()

    def _open_settings(self) -> None:
        dlg = SettingsDialog(self.config, parent=self.hud)
        if dlg.exec():
            self.config = dlg.result_config()
            self.config.save()
            self.agent.reload_config(self.config)
            self.hud.update_provider_badge(self.config)
            self.hud.set_status(f"Saved settings ({self.config.provider.value} · {self.config.model}).")

    def _toggle_hud_visibility(self) -> None:
        if self.hud.isVisible():
            self.hud.hide()
        else:
            self.hud.show()
            self.hud.raise_()
            self.hud.activateWindow()
            self.hud.input_box.setFocus()

    def run(self) -> int:
        self.overlay.show()
        self.hud.show()
        return self.qt_app.exec()
