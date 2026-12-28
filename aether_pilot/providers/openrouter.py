"""OpenRouter provider for Aether Pilot (100+ vision models with one API key)."""

from __future__ import annotations

from aether_pilot.providers.openai_provider import OpenAIProvider


class OpenRouterProvider(OpenAIProvider):
    """OpenAI-compatible provider routed through OpenRouter."""

    name = "openrouter"
    BRIEF_OPTIONS = {"reasoning": {"effort": "low"}}

    def __init__(
        self,
        api_key: str,
        model: str,
        base_url: str = "https://openrouter.ai/api/v1",
        timeout: float = 45.0,
        max_retries: int = 2,
    ) -> None:
        super().__init__(
            api_key=api_key,
            model=model,
            base_url=base_url,
            extra_headers={
                "HTTP-Referer": "https://github.com/dromadi/aether-pilot",
                "X-Title": "Aether Pilot",
            },
            timeout=timeout,
            max_retries=max_retries,
        )
