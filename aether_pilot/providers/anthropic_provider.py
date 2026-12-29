"""Anthropic Claude vision provider for Aether Pilot."""

from __future__ import annotations

from typing import Any

from aether_pilot.providers.base import HttpPlanProvider, PlanRequest
from aether_pilot.screen import ScreenFrame


class AnthropicProvider(HttpPlanProvider):
    """Calls Anthropic Messages API with JPEG vision blocks, pooling & retries."""

    name = "anthropic"
    API_URL = "https://api.anthropic.com/v1/messages"
    API_VERSION = "2023-06-01"

    def _build_request(self, system_prompt: str, user_prompt: str, frame: ScreenFrame) -> PlanRequest:
        image = {"type": "base64", "media_type": "image/jpeg", "data": frame.base64_jpeg}
        return PlanRequest(
            url=self.API_URL,
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": self.API_VERSION,
                "content-type": "application/json",
            },
            payload={
                "model": self.model,
                "max_tokens": 4096,
                # The instructions are the same in every step, so let the server reuse them
                "system": [
                    {
                        "type": "text",
                        "text": system_prompt,
                        "cache_control": {"type": "ephemeral"},
                    }
                ],
                "messages": [
                    {
                        "role": "user",
                        "content": [
                            {"type": "image", "source": image},
                            {"type": "text", "text": user_prompt},
                        ],
                    }
                ],
            },
            brief={"output_config": {"effort": "low"}},
            stream_payload={"stream": True},
        )

    def _answer_text(self, data: dict[str, Any]) -> str:
        return "\n".join(b["text"] for b in data.get("content", []) if b.get("type") == "text")

    def _delta_text(self, event: dict[str, Any]) -> str:
        delta = event.get("delta") or {}
        return str(delta.get("text") or "") if delta.get("type") == "text_delta" else ""
