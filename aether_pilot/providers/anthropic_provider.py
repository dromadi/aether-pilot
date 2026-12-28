"""Anthropic Claude vision provider for Aether Pilot."""

from __future__ import annotations

import httpx

from aether_pilot.actions import AgentPlan
from aether_pilot.providers.base import (
    BaseProvider,
    ProviderError,
    StepHistoryItem,
    build_system_prompt,
    build_user_prompt,
    extract_plan_from_text,
)
from aether_pilot.screen import ScreenFrame


class AnthropicProvider(BaseProvider):
    """Calls Anthropic Messages API with JPEG vision blocks."""

    name = "anthropic"
    API_URL = "https://api.anthropic.com/v1/messages"
    API_VERSION = "2023-06-01"

    async def plan_step(
        self,
        goal: str,
        frame: ScreenFrame,
        history: list[StepHistoryItem],
        steering_notes: list[str] | None = None,
        custom_instructions: str = "",
        allow_shell: bool = False,
        mcp_tools_doc: str = "",
    ) -> AgentPlan:
        self._require_key()
        system_prompt = build_system_prompt(custom_instructions, allow_shell, mcp_tools_doc)
        user_prompt = build_user_prompt(
            goal=goal,
            history=history,
            steering_notes=steering_notes or [],
            monitor_width=frame.monitor.width,
            monitor_height=frame.monitor.height,
        )

        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": self.API_VERSION,
            "content-type": "application/json",
        }
        payload = {
            "model": self.model,
            "max_tokens": 1024,
            "temperature": 0.15,
            "system": system_prompt,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "source": {
                                "type": "base64",
                                "media_type": "image/jpeg",
                                "data": frame.base64_jpeg,
                            },
                        },
                        {"type": "text", "text": user_prompt},
                    ],
                }
            ],
        }

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(self.API_URL, headers=headers, json=payload)
        except httpx.HTTPError as exc:
            raise ProviderError(f"Anthropic network error: {exc}") from exc

        if resp.status_code >= 400:
            raise ProviderError(f"Anthropic API error ({resp.status_code}): {resp.text[:400]}")

        data = resp.json()
        try:
            text_blocks = [
                block["text"]
                for block in data.get("content", [])
                if block.get("type") == "text"
            ]
            text = "\n".join(text_blocks)
        except (KeyError, TypeError) as exc:
            raise ProviderError(f"Unexpected Anthropic response shape: {data}") from exc

        return extract_plan_from_text(text)
