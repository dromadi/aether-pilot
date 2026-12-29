"""Jarvis-style Voice Output (Text-to-Speech) for Aether Pilot.

Supports non-blocking speech synthesis with instant barge-in cancellation:
- `system`: zero-dependency OS native speech (`say` on macOS, `System.Speech` on
  Windows, `spd-say` / `espeak-ng` / `espeak` on Linux)
- `openai`: natural neural voice via OpenAI `tts-1` (played with `ffplay`/`afplay`
  or `sounddevice`)
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
import sys
import threading
from typing import Optional

from aether_pilot.config import AetherConfig, TTSBackend
from aether_pilot.platform_utils import child_env, windows_no_window_kwargs


def is_system_tts_available() -> bool:
    if sys.platform == "darwin":
        return shutil.which("say") is not None
    if os.name == "nt":
        return shutil.which("powershell") is not None
    return any(shutil.which(cmd) is not None for cmd in ("spd-say", "espeak-ng", "espeak"))


class JarvisSpeaker:
    """Non-blocking background speech synthesizer with instant barge-in stop."""

    def __init__(self, config: AetherConfig) -> None:
        self.config = config
        self._proc: Optional[subprocess.Popen] = None
        self._lock = threading.Lock()
        self._turn = 0  # changes when speech that has not begun yet must stay silent

    def reload_config(self, config: AetherConfig) -> None:
        self.config = config
        if config.tts_backend == TTSBackend.OFF:
            self.stop()

    def stop(self) -> int:
        """Immediately interrupt any ongoing speech (barge-in / emergency stop)."""
        with self._lock:
            self._turn += 1
            if self._proc is not None and self._proc.poll() is None:
                try:
                    self._proc.terminate()
                except OSError:
                    pass
            self._proc = None
            return self._turn

    def speak(self, text: str) -> None:
        """Speak a short status update asynchronously if TTS is enabled."""
        cleaned = (text or "").strip()
        if not cleaned or self.config.tts_backend == TTSBackend.OFF:
            return

        # Cancel any older unfinished utterance before speaking the new one
        turn = self.stop()
        cmd = self._build_system_command(cleaned[:280])
        if not cmd:
            return

        def _runner() -> None:
            with self._lock:
                if turn != self._turn:
                    return  # stopped or replaced before it began
                try:
                    proc = self._proc = subprocess.Popen(
                        cmd,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        env=child_env(),
                        **windows_no_window_kwargs(),
                    )
                except OSError:
                    return
            try:
                proc.wait(timeout=60)
            except subprocess.TimeoutExpired:
                proc.kill()

        threading.Thread(target=_runner, daemon=True).start()

    @staticmethod
    def _build_system_command(text: str) -> Optional[list[str]]:
        text = text.lstrip("- ")  # never let speech text be read as a CLI option
        if not text:
            return None
        if sys.platform == "darwin" and shutil.which("say"):
            return ["say", text]
        if os.name == "nt" and shutil.which("powershell"):
            # Base64 keeps model text out of the script: PowerShell also treats curly
            # quotes as string delimiters, so escaping only ' allows code injection.
            encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
            ps = (
                "Add-Type -AssemblyName System.Speech; "
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer; "
                "$t = [Text.Encoding]::UTF8.GetString("
                f"[Convert]::FromBase64String('{encoded}')); "
                "$s.Speak($t);"
            )
            return ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps]
        for binary in ("spd-say", "espeak-ng", "espeak"):
            if shutil.which(binary):
                return [binary, text]
        return None
