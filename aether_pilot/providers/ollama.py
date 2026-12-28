"""Local offline Ollama vision provider for Aether Pilot (Qwen-VL, Llama Vision, Gemma 3, LLaVA)."""

from __future__ import annotations

from typing import Any

from aether_pilot.platform_utils import is_loopback_url
from aether_pilot.providers.base import HttpPlanProvider, PlanRequest, ProviderError
from aether_pilot.screen import ScreenFrame


class OllamaProvider(HttpPlanProvider):
    """Runs 100% locally via Ollama's /api/chat multimodal endpoint (no API key required)."""

    name = "ollama"

    def __init__(
        self,
        model: str = "qwen2.5vl:7b",
        base_url: str = "http://localhost:11434",
        timeout: float = 90.0,
        max_retries: int = 1,
    ) -> None:
        super().__init__(api_key="local", model=model, timeout=timeout, max_retries=max_retries)
        self.base_url = base_url.rstrip("/")
        self.trust_env = not is_loopback_url(self.base_url)

    def _build_request(self, system_prompt: str, user_prompt: str, frame: ScreenFrame) -> PlanRequest:
        return PlanRequest(
            url=f"{self.base_url}/api/chat",
            payload={
                "model": self.model,
                "stream": False,
                "format": "json",
                "options": {"temperature": 0.15},
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt, "images": [frame.base64_jpeg]},
                ],
            },
            stream_payload={"stream": True},
        )

    def _safe_error(self, message: str) -> ProviderError:
        return super()._safe_error(
            f"Ollama error at {self.base_url} (ensure `ollama serve` is running and "
            f"`ollama pull {self.model}` succeeded): {message}"
        )

    def _answer_text(self, data: dict[str, Any]) -> str:
        return data["message"]["content"]

    def _delta_text(self, event: dict[str, Any]) -> str:
        return str((event.get("message") or {}).get("content") or "")
