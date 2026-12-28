"""Local offline Ollama vision provider for Aether Pilot (Qwen-VL, Llama Vision, Gemma 3, LLaVA)."""

from __future__ import annotations

from aether_pilot.actions import AgentPlan
from aether_pilot.platform_utils import is_loopback_url
from aether_pilot.providers.base import (
    BaseProvider,
    ProviderError,
    StepHistoryItem,
    build_system_prompt,
    build_user_prompt,
    extract_plan_from_text,
)
from aether_pilot.screen import ScreenFrame


class OllamaProvider(BaseProvider):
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

    async def plan_step(
        self,
        goal: str,
        frame: ScreenFrame,
        history: list[StepHistoryItem],
        steering_notes: list[str] | None = None,
        custom_instructions: str = "",
        allow_shell: bool = False,
        mcp_tools_doc: str = "",
        ocr_context: str = "",
        screen_unchanged: bool = False,
    ) -> AgentPlan:
        system_prompt = build_system_prompt(
            custom_instructions=custom_instructions,
            allow_shell=allow_shell,
            mcp_tools_doc=mcp_tools_doc,
        )
        user_prompt = build_user_prompt(
            goal=goal,
            history=history,
            steering_notes=steering_notes or [],
            monitor_width=frame.monitor.width,
            monitor_height=frame.monitor.height,
            ocr_context=ocr_context,
            screen_unchanged=screen_unchanged,
        )

        payload = {
            "model": self.model,
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.15},
            "messages": [
                {"role": "system", "content": system_prompt},
                {
                    "role": "user",
                    "content": user_prompt,
                    "images": [frame.base64_jpeg],
                },
            ],
        }

        try:
            data = await self._post_json_with_retry(
                f"{self.base_url}/api/chat",
                json_payload=payload,
            )
        except ProviderError as exc:
            raise ProviderError(
                f"Ollama error at {self.base_url} (ensure `ollama serve` is running and "
                f"`ollama pull {self.model}` succeeded): {exc}"
            ) from exc

        try:
            text = data["message"]["content"]
        except (KeyError, TypeError) as exc:
            raise ProviderError(f"Unexpected Ollama response shape: {data}") from exc

        return extract_plan_from_text(text)
