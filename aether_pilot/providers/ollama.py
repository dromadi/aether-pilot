"""Local offline Ollama vision provider for Aether Pilot (Qwen-VL, Llama Vision, Gemma 3, LLaVA)."""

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


class OllamaProvider(BaseProvider):
    """Runs 100% locally via Ollama's /api/chat multimodal endpoint (no API key required)."""

    name = "ollama"

    def __init__(
        self,
        model: str = "qwen2.5vl:7b",
        base_url: str = "http://localhost:11434",
        timeout: float = 90.0,
    ) -> None:
        super().__init__(api_key="local", model=model, timeout=timeout)
        self.base_url = base_url.rstrip("/")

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
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(f"{self.base_url}/api/chat", json=payload)
        except httpx.HTTPError as exc:
            raise ProviderError(
                f"Cannot reach local Ollama at {self.base_url}. "
                f"Make sure Ollama is running (`ollama serve`) and model `{self.model}` is pulled. ({exc})"
            ) from exc

        if resp.status_code >= 400:
            raise ProviderError(f"Ollama error ({resp.status_code}): {resp.text[:400]}")

        data = resp.json()
        try:
            text = data["message"]["content"]
        except (KeyError, TypeError) as exc:
            raise ProviderError(f"Unexpected Ollama response shape: {data}") from exc

        return extract_plan_from_text(text)
