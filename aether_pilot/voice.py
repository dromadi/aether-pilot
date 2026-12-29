"""Voice capture and transcription for Aether Pilot.

Supports thread-safe microphone recording (via sounddevice) and
transcribing audio using:
1. Local offline Whisper (`faster-whisper`) — private, zero API cost
2. Google Gemini multimodal audio
3. OpenAI Whisper API
"""

from __future__ import annotations

import asyncio
import base64
import io
import math
import tempfile
import threading
import time
import wave
from array import array
from collections.abc import Callable
from pathlib import Path
from typing import Optional

import httpx

from aether_pilot.audit_log import redact_secrets
from aether_pilot.config import AetherConfig, ProviderName, STTBackend


class VoiceError(RuntimeError):
    """Raised when voice recording or transcription fails."""


def _load_sounddevice():
    """Import sounddevice, or explain what is missing."""
    try:
        import sounddevice as sd
    except ImportError as exc:
        raise VoiceError(
            "Voice dependencies not installed. Run: pip install 'aether-pilot[voice]'"
        ) from exc
    except OSError as exc:  # the PortAudio system library is absent (mostly on Linux)
        raise VoiceError(
            "PortAudio library not found. On Debian/Ubuntu run: sudo apt install libportaudio2"
        ) from exc
    return sd


def is_microphone_available() -> tuple[bool, str]:
    """Return (usable, short explanation) without opening the microphone."""
    try:
        sd = _load_sounddevice()
        return True, str(sd.query_devices(kind="input")["name"])
    except VoiceError as exc:
        return False, str(exc)
    except Exception as exc:
        return False, f"No microphone found ({exc})"


def pcm16_rms(pcm: bytes) -> float:
    """Loudness of 16-bit mono PCM."""
    samples = array("h")
    samples.frombytes(pcm[: len(pcm) // 2 * 2])
    if not samples:
        return 0.0
    return math.sqrt(sum(s * s for s in samples) / len(samples))


class SilenceDetector:
    """Decides when a spoken command has ended, adapting to the room's background noise."""

    def __init__(self, end_silence: float = 1.2, no_speech_timeout: float = 8.0) -> None:
        self.end_silence = end_silence
        self.no_speech_timeout = no_speech_timeout
        self._noise = float("inf")
        self._speech = 0.0
        self._quiet = 0.0

    @property
    def heard_speech(self) -> bool:
        return self._speech >= 0.2  # a click or cough is shorter

    def feed(self, pcm: bytes, seconds: float) -> bool:
        """Add one audio block; return True once recording should stop."""
        level = pcm16_rms(pcm)
        if level > 0:  # drivers often deliver pure zeros first; also follow a room getting louder
            self._noise = min(self._noise * 1.005, level)
        if level > max(250.0, min(self._noise, 5000.0) * 3):
            self._speech += seconds
            self._quiet = 0.0
        else:
            self._quiet += seconds
        return self._quiet >= (self.end_silence if self.heard_speech else self.no_speech_timeout)


class VoiceRecorder:
    """Microphone recorder that outputs 16kHz mono WAV and can stop itself after speech."""

    def __init__(self, sample_rate: int = 16000) -> None:
        self.sample_rate = sample_rate
        self._chunks: list[bytes] = []
        self._lock = threading.Lock()
        self._stream = None
        self.is_recording = False
        self.heard_speech = False  # only known when recording with `on_silence`

    def start(self, on_silence: Optional[Callable[[], None]] = None) -> None:
        """Start recording. `on_silence` is called once, from the audio thread, when the
        user has finished speaking."""
        if self.is_recording:
            return
        sd = _load_sounddevice()
        detector = SilenceDetector() if on_silence is not None else None
        with self._lock:
            self._chunks = []
        self.heard_speech = False

        def _callback(indata, frames, time_info, status):  # noqa: ARG001
            nonlocal detector
            chunk = bytes(indata)
            with self._lock:
                self._chunks.append(chunk)
            if detector is None:
                return
            ended = detector.feed(chunk, frames / self.sample_rate)
            self.heard_speech = detector.heard_speech
            if ended:
                detector = None
                on_silence()  # type: ignore[misc]

        try:
            self._stream = sd.RawInputStream(
                samplerate=self.sample_rate,
                channels=1,
                dtype="int16",
                blocksize=self.sample_rate // 20,  # 50 ms
                callback=_callback,
            )
            self._stream.start()
            self.is_recording = True
        except Exception as exc:
            self._stream = None
            self.is_recording = False
            raise VoiceError(f"Could not open microphone input stream: {exc}") from exc

    def stop(self) -> bytes:
        if not self.is_recording:
            return b""
        self.is_recording = False
        _close_stream(self._stream)
        self._stream = None

        with self._lock:
            audio = b"".join(self._chunks)
            self._chunks = []
        if not audio:
            return b""

        buf = io.BytesIO()
        with wave.open(buf, "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)  # int16
            wf.setframerate(self.sample_rate)
            wf.writeframes(audio)
        return buf.getvalue()


def _close_stream(stream) -> None:
    if stream is not None:
        try:
            stream.stop()
            stream.close()
        except Exception:
            pass


class LiveAudio:
    """Continuous microphone input (16 kHz) plus speaker output (24 kHz) for live sessions.

    There is no echo cancellation, so unless `headphones` is set the microphone is replaced by
    silence while the agent's voice is playing; otherwise the agent would interrupt itself.
    """

    INPUT_RATE = 16000
    OUTPUT_RATE = 24000
    _ECHO_TAIL_SECONDS = 0.3

    def __init__(self, on_chunk: Callable[[bytes], None], headphones: bool = False) -> None:
        self._on_chunk = on_chunk
        self._headphones = headphones
        self._buffer = bytearray()
        self._lock = threading.Lock()
        self._last_played = 0.0
        self._input = None
        self._output = None
        self.muted = False

    @property
    def is_playing(self) -> bool:
        with self._lock:
            pending = bool(self._buffer)
        return pending or time.monotonic() - self._last_played < self._ECHO_TAIL_SECONDS

    def _on_input(self, indata, frames, time_info, status) -> None:  # noqa: ARG002
        chunk = bytes(indata)
        if self.muted or (not self._headphones and self.is_playing):
            chunk = bytes(len(chunk))  # silence keeps the stream continuous
        self._on_chunk(chunk)

    def _on_output(self, outdata, frames, time_info, status) -> None:  # noqa: ARG002
        size = len(outdata)
        with self._lock:
            chunk = bytes(self._buffer[:size])
            del self._buffer[:size]
        if chunk:
            self._last_played = time.monotonic()
        outdata[:] = chunk + bytes(size - len(chunk))

    def start(self) -> None:
        sd = _load_sounddevice()
        try:
            self._output = sd.RawOutputStream(
                samplerate=self.OUTPUT_RATE, channels=1, dtype="int16", callback=self._on_output
            )
            self._output.start()
            self._input = sd.RawInputStream(
                samplerate=self.INPUT_RATE,
                channels=1,
                dtype="int16",
                blocksize=self.INPUT_RATE // 20,  # 50 ms
                callback=self._on_input,
            )
            self._input.start()
        except Exception as exc:
            self.close()
            raise VoiceError(f"Could not open microphone or speaker: {exc}") from exc

    def play(self, pcm: bytes) -> None:
        with self._lock:
            self._buffer.extend(pcm)

    def clear(self) -> None:
        """Drop speech that has not been played yet (the user interrupted)."""
        with self._lock:
            self._buffer.clear()

    def close(self) -> None:
        self.clear()
        _close_stream(self._input)
        _close_stream(self._output)
        self._input = self._output = None


_LOCAL_WHISPER_CACHE: dict[str, object] = {}
_WHISPER_LOCK = threading.Lock()


def _local_whisper_available() -> bool:
    try:
        import faster_whisper  # noqa: F401

        return True
    except ImportError:
        return False


def _transcribe_local_whisper_sync(wav_bytes: bytes, model_size: str, language: str) -> str:
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise VoiceError(
            "Local Whisper requires 'faster-whisper'. Run: pip install 'aether-pilot[local-voice]'"
        ) from exc

    with _WHISPER_LOCK:
        model = _LOCAL_WHISPER_CACHE.get(model_size)
        if model is None:
            model = WhisperModel(model_size, device="auto", compute_type="int8")
            _LOCAL_WHISPER_CACHE[model_size] = model

    with tempfile.NamedTemporaryFile(suffix=".wav", delete=False) as tmp:
        tmp.write(wav_bytes)
        tmp_path = Path(tmp.name)

    try:
        segments, _ = model.transcribe(  # type: ignore[attr-defined]
            str(tmp_path),
            language=language or None,
            vad_filter=True,
        )
        return " ".join(seg.text.strip() for seg in segments).strip()
    finally:
        tmp_path.unlink(missing_ok=True)


async def transcribe_audio(wav_bytes: bytes, config: AetherConfig) -> str:
    """Transcribe recorded WAV audio using local Whisper, Gemini, or OpenAI Whisper."""
    if not wav_bytes:
        return ""

    backend = config.stt_backend
    gemini_key = config.active_api_key(ProviderName.GEMINI)
    openai_key = config.active_api_key(ProviderName.OPENAI)

    try:
        if backend == STTBackend.LOCAL_WHISPER:
            return await asyncio.to_thread(
                _transcribe_local_whisper_sync,
                wav_bytes,
                config.whisper_model_size,
                config.voice_language,
            )
        if backend == STTBackend.GEMINI:
            if not gemini_key:
                raise VoiceError("STT backend is set to Gemini, but GEMINI_API_KEY is missing.")
            return await _transcribe_gemini(wav_bytes, gemini_key, config.voice_language)
        if backend == STTBackend.OPENAI:
            if not openai_key:
                raise VoiceError("STT backend is set to OpenAI, but OPENAI_API_KEY is missing.")
            return await _transcribe_openai(wav_bytes, openai_key, config.voice_language)

        # AUTO mode: prefer local Whisper when using Ollama or if installed offline; otherwise cloud
        if config.provider == ProviderName.OLLAMA and _local_whisper_available():
            return await asyncio.to_thread(
                _transcribe_local_whisper_sync,
                wav_bytes,
                config.whisper_model_size,
                config.voice_language,
            )
        if config.provider == ProviderName.GEMINI and gemini_key:
            return await _transcribe_gemini(wav_bytes, gemini_key, config.voice_language)
        if openai_key:
            return await _transcribe_openai(wav_bytes, openai_key, config.voice_language)
        if gemini_key:
            return await _transcribe_gemini(wav_bytes, gemini_key, config.voice_language)
        if _local_whisper_available():
            return await asyncio.to_thread(
                _transcribe_local_whisper_sync,
                wav_bytes,
                config.whisper_model_size,
                config.voice_language,
            )
    except VoiceError as exc:
        raise VoiceError(redact_secrets(str(exc), config.all_secrets())) from exc
    except httpx.HTTPError as exc:
        safe = redact_secrets(str(exc), config.all_secrets())
        raise VoiceError(f"Voice STT network error: {safe}") from exc

    raise VoiceError(
        "Voice transcription requires 'faster-whisper' (local offline) or a GEMINI_API_KEY / OPENAI_API_KEY."
    )


async def _transcribe_gemini(wav_bytes: bytes, api_key: str, language: str) -> str:
    b64 = base64.b64encode(wav_bytes).decode("ascii")
    url = "https://generativelanguage.googleapis.com/v1beta/models/gemini-3.5-flash-lite:generateContent"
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
    }
    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(url, headers={"x-goog-api-key": api_key}, json=payload)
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
