"""OpenAI vision provider for Aether Pilot (GPT-6 family, etc.)."""

from __future__ import annotations

from aether_pilot.actions import AgentPlan
from aether_pilot.providers.base import (
    BaseProvider,
    StepHistoryItem,
    build_system_prompt,
    build_user_prompt,
    extract_plan_from_text,
)
from aether_pilot.screen import ScreenFrame


class OpenAIProvider(BaseProvider):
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
        self._require_key()
        system_prompt = build_system_prompt(custom_instructions, allow_shell, mcp_tools_doc)
        user_prompt = build_user_prompt(
            goal=goal,
            history=history,
            steering_notes=steering_notes or [],
            monitor_width=frame.monitor.width,
            monitor_height=frame.monitor.height,
            ocr_context=ocr_context,
            screen_unchanged=screen_unchanged,
        )

        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            **self.extra_headers,
        }
        payload = {
            "model": self.model,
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

        data = await self._post_plan(
            f"{self.base_url}/chat/completions",
            headers=headers,
            json_payload=payload,
            brief=self.BRIEF_OPTIONS,
        )
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError) as exc:
            raise self._safe_error(f"Unexpected {self.name} response shape: {data}") from exc

        return extract_plan_from_text(text)
