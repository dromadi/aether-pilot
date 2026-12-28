"""Voice capture and transcription for Aether Pilot.

Supports recording from the microphone (via sounddevice + numpy) and
transcribing audio using either Google Gemini (multimodal audio) or
OpenAI Whisper, depending on which API key is configured.
"""

from __future__ import annotations

import base64
import io
import wave
from typing import Optional

import httpx

from aether_pilot.config import AetherConfig, ProviderName


class VoiceError(RuntimeError):
    """Raised when voice recording or transcription fails."""


class VoiceRecorder:
    """Toggle-based microphone recorder that outputs 16kHz mono WAV bytes."""

    def __init__(self, sample_rate: int = 16000) -> None:
        self.sample_rate = sample_rate
        self._frames: list = []
        self._stream = None
        self.is_recording = False

    def start(self) -> None:
        if self.is_recording:
            return
        try:
            import numpy as np  # noqa: F401
            import sounddevice as sd
        except ImportError as exc:
            raise VoiceError(
                "Voice dependencies not installed. Run: pip install 'aether-pilot[voice]'"
            ) from exc

        self._frames = []

        def _callback(indata, frames, time_info, status):  # noqa: ARG001
            self._frames.append(indata.copy())

        self._stream = sd.InputStream(
            samplerate=self.sample_rate,
            channels=1,
            dtype="int16",
            callback=_callback,
        )
        self._stream.start()
        self.is_recording = True

    def stop(self) -> bytes:
        if not self.is_recording:
            return b""
        self.is_recording = False
        if self._stream is not None:
            self._stream.stop()
            self._stream.close()
            self._stream = None

        if not self._frames:
            return b""

        import numpy as np

        audio = np.concatenate(self._frames, axis=0)
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)  # int16
            wf.setframerate(self.sample_rate)
            wf.writeframes(audio.tobytes())
        return buf.getvalue()


async def transcribe_audio(wav_bytes: bytes, config: AetherConfig) -> str:
    """Transcribe recorded WAV audio using Gemini or OpenAI Whisper."""
    if not wav_bytes:
        return ""

    # Prefer Gemini if active or key available, otherwise OpenAI Whisper
    gemini_key = config.active_api_key(ProviderName.GEMINI)
    openai_key = config.active_api_key(ProviderName.OPENAI)

    if config.provider == ProviderName.GEMINI and gemini_key:
        return await _transcribe_gemini(wav_bytes, gemini_key, config.voice_language)
    if openai_key:
        return await _transcribe_openai(wav_bytes, openai_key, config.voice_language)
    if gemini_key:
        return await _transcribe_gemini(wav_bytes, gemini_key, config.voice_language)

    raise VoiceError(
        "Voice transcription requires either a GEMINI_API_KEY or OPENAI_API_KEY in Settings."
    )


async def _transcribe_gemini(wav_bytes: bytes, api_key: str, language: str) -> str:
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:generateContent"
    payload = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {
                        "text": (
                            f"Transcribe the following spoken command verbatim "
                            f"(primary language hint: {language}). Return ONLY the transcript text."
                        )
                    },
                    {"inline_data": {"mime_type": "audio/wav", "data": b64}},
                ],
            }
        ],
        "generationConfig": {"temperature": 0.0},
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(url, params={"key": api_key}, json=payload)
    if resp.status_code >= 400:
        raise VoiceError(f"Gemini STT error ({resp.status_code}): {resp.text[:300]}")
    data = resp.json()
    try:
        return str(data["candidates"][0]["content"]["parts"][0]["text"]).strip()
    except (KeyError, IndexError, TypeError) as exc:
        raise VoiceError(f"Unexpected Gemini STT response: {data}") from exc


async def _transcribe_openai(wav_bytes: bytes, api_key: str, language: str) -> str:
    headers = {"Authorization": f"Bearer {api_key}"}
    files = {"file": ("command.wav", wav_bytes, "audio/wav")}
    data: dict[str, Optional[str]] = {"model": "whisper-1"}
    if language:
        data["language"] = language
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            "https://api.openai.com/v1/audio/transcriptions",
            headers=headers,
            files=files,
            data=data,
        )
    if resp.status_code >= 400:
        raise VoiceError(f"OpenAI Whisper error ({resp.status_code}): {resp.text[:300]}")
    return str(resp.json().get("text", "")).strip()
