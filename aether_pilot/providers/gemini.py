"""Google Gemini vision & computer-use provider for Aether Pilot."""

from __future__ import annotations

from typing import Any

from aether_pilot.providers.base import HttpPlanProvider, PlanRequest
from aether_pilot.screen import ScreenFrame


class GeminiProvider(HttpPlanProvider):
    """Calls Google Gemini's generateContent API with JSON mode, pooling & retries."""

    name = "gemini"
    BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

    def _build_request(self, system_prompt: str, user_prompt: str, frame: ScreenFrame) -> PlanRequest:
        image = {"mime_type": "image/jpeg", "data": frame.base64_jpeg}
        generation = {"responseMimeType": "application/json"}
        return PlanRequest(
            url=f"{self.BASE_URL}/{self.model}:generateContent",
            stream_url=f"{self.BASE_URL}/{self.model}:streamGenerateContent",
            headers={"x-goog-api-key": self.api_key},  # an address ends up in logs more easily
            stream_params={"alt": "sse"},
            payload={
                "system_instruction": {"parts": [{"text": system_prompt}]},
                "contents": [
                    {"role": "user", "parts": [{"text": user_prompt}, {"inline_data": image}]}
                ],
                "generationConfig": generation,
            },
            brief={"generationConfig": {**generation, "thinkingConfig": {"thinkingLevel": "low"}}},
        )

    @staticmethod
    def _text_of(content: dict[str, Any]) -> str:
        parts = content.get("parts") or []
        return "".join(p["text"] for p in parts if "text" in p and not p.get("thought"))

    def _answer_text(self, data: dict[str, Any]) -> str:
        return self._text_of({"parts": data["candidates"][0]["content"]["parts"]})

    def _delta_text(self, event: dict[str, Any]) -> str:
        blocked = (event.get("promptFeedback") or {}).get("blockReason")
        if blocked:
            raise self._safe_error(f"Gemini refused this request: {blocked}")
        candidates = event.get("candidates") or [{}]
        return self._text_of(candidates[0].get("content") or {})
