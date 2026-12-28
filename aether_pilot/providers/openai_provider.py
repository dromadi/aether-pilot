"""OpenAI vision provider for Aether Pilot (GPT-4o, GPT-4.1, GPT-5, etc.)."""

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


class OpenAIProvider(BaseProvider):
    """Calls OpenAI Chat Completions API with high-detail vision + JSON mode."""

    name = "openai"
    DEFAULT_BASE_URL = "https://api.openai.com/v1"

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = DEFAULT_BASE_URL,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 45.0,
    ) -> None:
        super().__init__(api_key=api_key, model=model, timeout=timeout)
        self.base_url = base_url.rstrip("/")
        self.extra_headers = extra_headers or {}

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
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            **self.extra_headers,
        }
        payload = {
            "model": self.model,
            "temperature": 0.15,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": user_prompt},
                        {
                            "type": "image_url",
                            "image_url": {
                                "url": frame.data_url,
                                "detail": "high",
                            },
                        },
                    ],
                },
            ],
        }

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(
                    f"{self.base_url}/chat/completions",
                    headers=headers,
                    json=payload,
                )
        except httpx.HTTPError as exc:
            raise ProviderError(f"{self.name} network error: {exc}") from exc

        if resp.status_code >= 400:
            raise ProviderError(f"{self.name} API error ({resp.status_code}): {resp.text[:400]}")

        data = resp.json()
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise ProviderError(f"Unexpected {self.name} response shape: {data}") from exc

        return extract_plan_from_text(text)
