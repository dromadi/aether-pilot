"""Gemini Live full-duplex real-time WebSocket session for Aether Pilot.

Streams live screen JPEG frames + PCM16 microphone audio bidirectionally over
Google's BidiGenerateContent WebSocket API with barge-in support and automatic
secret redaction on errors.
"""

from __future__ import annotations

import base64
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any, Optional

from aether_pilot.actions import AgentPlan
from aether_pilot.audit_log import redact_secrets
from aether_pilot.providers.base import (
    ProviderError,
    build_system_prompt,
    extract_plan_from_text,
)


@dataclass
class LiveSessionConfig:
    api_key: str
    model: str = "gemini-2.0-flash-live-001"
    custom_instructions: str = ""
    allow_shell: bool = False
    mcp_tools_doc: str = ""

    @property
    def ws_url(self) -> str:
        return (
            "wss://generativelanguage.googleapis.com/ws/"
            "google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"
            f"?key={self.api_key}"
        )


class GeminiLiveSession:
    """Async bidirectional WebSocket client for Gemini Live real-time audio + vision."""

    def __init__(self, config: LiveSessionConfig) -> None:
        if not config.api_key.strip():
            raise ProviderError("GeminiLiveSession requires a GEMINI_API_KEY.")
        self.config = config
        self._ws: Any = None

    def _safe_error(self, message: str) -> ProviderError:
        return ProviderError(redact_secrets(message, (self.config.api_key,)))

    def build_setup_payload(self) -> dict[str, Any]:
        system_text = build_system_prompt(
            custom_instructions=self.config.custom_instructions,
            allow_shell=self.config.allow_shell,
            mcp_tools_doc=self.config.mcp_tools_doc,
        )
        return {
            "setup": {
                "model": f"models/{self.config.model}",
                "generationConfig": {
                    "responseModalities": ["TEXT"],
                    "temperature": 0.15,
                },
                "systemInstruction": {
                    "parts": [{"text": system_text}],
                },
            }
        }

    @staticmethod
    def build_media_chunk_payload(mime_type: str, raw_bytes: bytes) -> dict[str, Any]:
        return {
            "realtimeInput": {
                "mediaChunks": [
                    {
                        "mimeType": mime_type,
                        "data": base64.b64encode(raw_bytes).decode("ascii"),
                    }
                ]
            }
        }

    @staticmethod
    def build_text_turn_payload(text: str, end_of_turn: bool = True) -> dict[str, Any]:
        return {
            "clientContent": {
                "turns": [{"role": "user", "parts": [{"text": text}]}],
                "turnComplete": end_of_turn,
            }
        }

    async def connect(self) -> None:
        try:
            import websockets
        except ImportError as exc:
            raise ProviderError(
                "Gemini Live requires 'websockets'. Run: pip install 'aether-pilot[live]'"
            ) from exc

        try:
            self._ws = await websockets.connect(self.config.ws_url, max_size=8 * 1024 * 1024)
            await self._ws.send(json.dumps(self.build_setup_payload()))
        except Exception as exc:
            await self.close()
            raise self._safe_error(f"Gemini Live WebSocket connection failed: {exc}") from exc

    async def send_screen_jpeg(self, jpeg_bytes: bytes) -> None:
        if self._ws is None:
            raise ProviderError("GeminiLiveSession is not connected.")
        try:
            await self._ws.send(json.dumps(self.build_media_chunk_payload("image/jpeg", jpeg_bytes)))
        except Exception as exc:
            raise self._safe_error(f"Gemini Live screen stream error: {exc}") from exc

    async def send_pcm16_audio(self, pcm_bytes: bytes, sample_rate: int = 16000) -> None:
        if self._ws is None:
            raise ProviderError("GeminiLiveSession is not connected.")
        try:
            await self._ws.send(
                json.dumps(self.build_media_chunk_payload(f"audio/pcm;rate={sample_rate}", pcm_bytes))
            )
        except Exception as exc:
            raise self._safe_error(f"Gemini Live audio stream error: {exc}") from exc

    async def send_text(self, text: str) -> None:
        if self._ws is None:
            raise ProviderError("GeminiLiveSession is not connected.")
        try:
            await self._ws.send(json.dumps(self.build_text_turn_payload(text)))
        except Exception as exc:
            raise self._safe_error(f"Gemini Live text turn error: {exc}") from exc

    async def next_plan(self) -> Optional[AgentPlan]:
        """Wait for the next completed model turn and parse it into an AgentPlan."""
        async for turn_text in self.receive_text_turns():
            return extract_plan_from_text(turn_text)
        return None

    async def receive_text_turns(self) -> AsyncIterator[str]:
        """Yield completed model text responses from the live WebSocket stream."""
        if self._ws is None:
            raise ProviderError("GeminiLiveSession is not connected.")

        buffer: list[str] = []
        try:
            async for raw in self._ws:
                msg = json.loads(raw)
                server_content: Optional[dict[str, Any]] = msg.get("serverContent")
                if not server_content:
                    continue
                if server_content.get("interrupted"):
                    buffer.clear()
                    continue
                model_turn = server_content.get("modelTurn") or {}
                for part in model_turn.get("parts", []):
                    if "text" in part:
                        buffer.append(str(part["text"]))
                if server_content.get("turnComplete") and buffer:
                    yield "".join(buffer)
                    buffer.clear()
        except Exception as exc:
            raise self._safe_error(f"Gemini Live receive stream error: {exc}") from exc

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
