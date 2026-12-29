"""WebSocket client for the Gemini Live API (BidiGenerateContent).

The model watches the screen, listens to the microphone, talks back, and controls the
computer through function calls. This module only speaks the wire protocol; the session
itself is driven by `aether_pilot.live`.
"""

from __future__ import annotations

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from aether_pilot.actions import ActionType, PilotAction, parse_action
from aether_pilot.audit_log import redact_secrets
from aether_pilot.platform_utils import within
from aether_pilot.providers.base import ProviderError, build_live_system_prompt

COMPUTER_TOOL = "computer"
INSPECT_TOOL = "inspect_screen"
DONE_TOOL = "task_done"

_WS_HOST = "wss://generativelanguage.googleapis.com"
_WS_PATH = "/ws/google.ai.generativelanguage.v1beta.GenerativeService.BidiGenerateContent"

# Setup rejected or bad key: connecting again would fail the same way
_FATAL_CLOSE_CODES = {1007, 1008}

_SPEECH_LANGUAGES = {"id": "id-ID", "en": "en-US"}

ACTION_FIELDS: dict[str, dict[str, Any]] = {
    **{
        name: {"type": "STRING"}
        for name in (
            "label", "text", "selector", "url", "key", "color", "reason",
            "command", "server", "tool", "arguments_json", "question", "summary",
        )
    },
    **{
        name: {"type": "INTEGER"}
        for name in (
            "x", "y", "start_x", "start_y", "end_x", "end_y", "width", "height",
            "element_id", "dom_id", "amount", "max_chars",
        )
    },
    "seconds": {"type": "NUMBER"},
    "duration": {"type": "NUMBER"},
    "press_enter": {"type": "BOOLEAN"},
    "clear_before": {"type": "BOOLEAN"},
    "launch_if_needed": {"type": "BOOLEAN"},
    "keys": {"type": "ARRAY", "items": {"type": "STRING"}},
    "button": {"type": "STRING", "enum": ["left", "right", "double"]},
    "direction": {"type": "STRING", "enum": ["up", "down", "left", "right"]},
    "operation": {"type": "STRING", "enum": ["paste", "copy"]},
    "kind": {"type": "STRING", "enum": ["box", "pointer", "note"]},
}


class LiveConnectionLost(ProviderError):
    """The socket closed. `retryable` tells whether reconnecting can help."""

    def __init__(self, message: str, retryable: bool) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass
class LiveSessionConfig:
    api_key: str
    model: str = "gemini-live-1"
    goal: str = ""  # empty = open conversation without a fixed goal
    language: str = ""
    custom_instructions: str = ""
    allow_shell: bool = False
    mcp_tools_doc: str = ""
    ws_host: str = _WS_HOST

    @property
    def ws_url(self) -> str:
        return f"{self.ws_host}{_WS_PATH}"


def parse_live_actions(args: Any) -> list[PilotAction]:
    """Validate the arguments of a `computer` call. Raises ValueError when malformed."""
    raw = args.get("actions") if isinstance(args, dict) else None
    if not isinstance(raw, list) or not raw:
        raise ValueError("`actions` must be a non-empty list.")
    actions = []
    for item in raw:
        if not isinstance(item, dict):
            raise ValueError("Each action must be an object.")
        item = dict(item)
        if "arguments_json" in item:
            arguments = item.pop("arguments_json") or {}
            item["arguments"] = json.loads(arguments) if isinstance(arguments, str) else arguments
        actions.append(parse_action(item))
    return actions


class GeminiLiveSession:
    """One logical live session, which can be resumed over several connections."""

    def __init__(self, config: LiveSessionConfig) -> None:
        if not config.api_key.strip():
            raise ProviderError("Live mode requires a Gemini API key. Add one in Settings.")
        self.config = config
        self.resume_handle = ""
        self._ws: Any = None

    def _redact(self, message: str) -> str:
        return redact_secrets(message, (self.config.api_key,))

    def _function_declarations(self) -> list[dict[str, Any]]:
        cfg = self.config
        excluded = set()
        if not cfg.goal:  # in a conversation the model simply speaks
            excluded |= {ActionType.ASK_USER, ActionType.DONE}
        if not cfg.allow_shell:
            excluded.add(ActionType.RUN_SHELL)
        if not cfg.mcp_tools_doc.strip():
            excluded.add(ActionType.CALL_MCP)
        types = [t.value for t in ActionType if t not in excluded]

        # BLOCKING: the model waits for the result, and speaking cancels a running call
        tools: list[dict[str, Any]] = [
            {
                "name": COMPUTER_TOOL,
                "description": "Perform mouse, keyboard, browser and on-screen drawing actions in order.",
                "parameters": {
                    "type": "OBJECT",
                    "properties": {
                        "actions": {
                            "type": "ARRAY",
                            "items": {
                                "type": "OBJECT",
                                "properties": {
                                    "type": {"type": "STRING", "enum": types},
                                    **ACTION_FIELDS,
                                },
                                "required": ["type"],
                            },
                        }
                    },
                    "required": ["actions"],
                },
                "behavior": "BLOCKING",
            },
            {
                "name": INSPECT_TOOL,
                "description": (
                    "List the buttons, fields and links on screen right now, with the element ids "
                    "that click_element, type_element, browser_click and browser_type need."
                ),
                "behavior": "BLOCKING",
            },
        ]
        if cfg.goal:
            tools.append(
                {
                    "name": DONE_TOOL,
                    "description": "Call once the user's goal is visibly achieved or cannot be achieved.",
                    "parameters": {
                        "type": "OBJECT",
                        "properties": {"summary": {"type": "STRING"}},
                        "required": ["summary"],
                    },
                    "behavior": "BLOCKING",
                }
            )
        return tools

    def build_setup_payload(self) -> dict[str, Any]:
        cfg = self.config
        generation: dict[str, Any] = {"responseModalities": ["AUDIO"]}
        language = _SPEECH_LANGUAGES.get(cfg.language)
        if language:
            generation["speechConfig"] = {"languageCode": language}
        return {
            "setup": {
                "model": f"models/{cfg.model}",
                "generationConfig": generation,
                "systemInstruction": {
                    "parts": [
                        {
                            "text": build_live_system_prompt(
                                goal=cfg.goal,
                                custom_instructions=cfg.custom_instructions,
                                allow_shell=cfg.allow_shell,
                                mcp_tools_doc=cfg.mcp_tools_doc,
                            )
                        }
                    ]
                },
                "tools": [{"functionDeclarations": self._function_declarations()}],
                "inputAudioTranscription": {},
                "outputAudioTranscription": {},
                # Without compression a session with video ends after two minutes
                "contextWindowCompression": {"slidingWindow": {}},
                "sessionResumption": {"handle": self.resume_handle} if self.resume_handle else {},
            }
        }

    @staticmethod
    def build_media_payload(kind: str, mime_type: str, raw: bytes) -> dict[str, Any]:
        """`kind` is "video" (JPEG frames) or "audio" (PCM16)."""
        data = base64.b64encode(raw).decode("ascii")
        return {"realtimeInput": {kind: {"mimeType": mime_type, "data": data}}}

    async def connect(self) -> None:
        """Open the socket and wait until the server has accepted the setup."""
        import websockets

        await self.close()
        try:
            self._ws = await websockets.connect(
                self.config.ws_url,
                additional_headers={"x-goog-api-key": self.config.api_key},
                max_size=16 * 1024 * 1024,
            )
        except Exception as exc:
            status = getattr(getattr(exc, "response", None), "status_code", 0)
            raise LiveConnectionLost(
                self._redact(f"Could not connect to Gemini Live: {exc}"),
                retryable=not 400 <= status < 500,
            ) from exc
        await self._send(self.build_setup_payload())
        try:
            await within(self._wait_for_setup(), 20)
        except asyncio.TimeoutError as exc:
            raise LiveConnectionLost("Gemini Live did not answer in time.", retryable=True) from exc

    async def _wait_for_setup(self) -> None:
        async for message in self.events():
            if "setupComplete" in message:
                return

    def _lost(self, exc: Exception) -> LiveConnectionLost:
        frame = getattr(exc, "rcvd", None)
        code = getattr(frame, "code", None)
        reason = getattr(frame, "reason", "") or str(exc)
        return LiveConnectionLost(
            self._redact(f"Gemini Live connection closed ({code or 'network'}): {reason}"),
            retryable=code not in _FATAL_CLOSE_CODES,
        )

    async def _send(self, payload: dict[str, Any]) -> None:
        if self._ws is None:
            raise ProviderError("GeminiLiveSession is not connected.")
        try:
            await self._ws.send(json.dumps(payload))
        except Exception as exc:
            raise self._lost(exc) from exc

    async def send_screen_jpeg(self, jpeg_bytes: bytes) -> None:
        await self._send(self.build_media_payload("video", "image/jpeg", jpeg_bytes))

    async def send_audio(self, pcm_bytes: bytes, sample_rate: int = 16000) -> None:
        await self._send(self.build_media_payload("audio", f"audio/pcm;rate={sample_rate}", pcm_bytes))

    async def send_text(self, text: str) -> None:
        await self._send({"realtimeInput": {"text": text}})

    async def send_tool_result(self, call_id: str, name: str, response: dict[str, Any]) -> None:
        await self._send(
            {
                "toolResponse": {
                    "functionResponses": [{"id": call_id, "name": name, "response": response}]
                }
            }
        )

    async def events(self) -> AsyncIterator[dict[str, Any]]:
        """Yield server messages until the connection closes, then raise LiveConnectionLost."""
        if self._ws is None:
            raise ProviderError("GeminiLiveSession is not connected.")
        while True:
            try:
                raw = await self._ws.recv()
            except Exception as exc:
                raise self._lost(exc) from exc
            message = json.loads(raw)
            update = message.get("sessionResumptionUpdate") or {}
            if update.get("resumable") and update.get("newHandle"):
                self.resume_handle = str(update["newHandle"])
            yield message

    async def close(self) -> None:
        ws, self._ws = self._ws, None
        if ws is not None:
            try:
                await ws.close()
            except Exception:
                pass
