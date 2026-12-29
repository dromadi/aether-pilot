"""OpenAI vision provider for Aether Pilot (GPT-6 family, etc.)."""

from __future__ import annotations

from typing import Any

from aether_pilot.providers.base import HttpPlanProvider, PlanRequest
from aether_pilot.screen import ScreenFrame


class OpenAIProvider(HttpPlanProvider):
    """Calls OpenAI Chat Completions API with high-detail vision, pooling & retries."""

    name = "openai"
    DEFAULT_BASE_URL = "https://api.openai.com/v1"
    BRIEF_OPTIONS: dict = {"reasoning_effort": "low"}

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = DEFAULT_BASE_URL,
        extra_headers: dict[str, str] | None = None,
        timeout: float = 45.0,
        max_retries: int = 2,
    ) -> None:
        super().__init__(api_key=api_key, model=model, timeout=timeout, max_retries=max_retries)
        self.base_url = base_url.rstrip("/")
        self.extra_headers = extra_headers or {}

    def _build_request(self, system_prompt: str, user_prompt: str, frame: ScreenFrame) -> PlanRequest:
        image = {"url": frame.data_url, "detail": "high"}
        return PlanRequest(
            url=f"{self.base_url}/chat/completions",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
                **self.extra_headers,
            },
            payload={
                "model": self.model,
                "response_format": {"type": "json_object"},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {
                        "role": "user",
                        "content": [
                            {"type": "text", "text": user_prompt},
                            {"type": "image_url", "image_url": image},
                        ],
                    },
                ],
            },
            brief=self.BRIEF_OPTIONS,
            stream_payload={"stream": True},
        )

    def _answer_text(self, data: dict[str, Any]) -> str:
        return data["choices"][0]["message"]["content"] or ""

    def _delta_text(self, event: dict[str, Any]) -> str:
        choices = event.get("choices") or [{}]
        return str((choices[0].get("delta") or {}).get("content") or "")
