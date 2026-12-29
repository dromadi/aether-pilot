"""Google Gemini vision & computer-use provider for Aether Pilot."""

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


class GeminiProvider(BaseProvider):
    """Calls Google Gemini's generateContent API with JSON mode, pooling & retries."""

    name = "gemini"
    BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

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

        url = f"{self.BASE_URL}/{self.model}:generateContent"
        payload = {
            "system_instruction": {"parts": [{"text": system_prompt}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"text": user_prompt},
                        {
                            "inline_data": {
                                "mime_type": "image/jpeg",
                                "data": frame.base64_jpeg,
                            }
                        },
                    ],
                }
            ],
            "generationConfig": {
                "responseMimeType": "application/json",
            },
        }

        data = await self._post_plan(
            url,
            headers={"x-goog-api-key": self.api_key},  # an address ends up in logs more easily
            json_payload=payload,
            brief={
                "generationConfig": {
                    **payload["generationConfig"],
                    "thinkingConfig": {"thinkingLevel": "low"},
                }
            },
        )
        try:
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p["text"] for p in parts if "text" in p and not p.get("thought"))
        except (KeyError, IndexError, TypeError) as exc:
            raise self._safe_error(f"Unexpected Gemini response shape: {data}") from exc

        return extract_plan_from_text(text)
