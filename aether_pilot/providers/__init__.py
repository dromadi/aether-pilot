"""Provider factory for Aether Pilot."""

from __future__ import annotations

from aether_pilot.config import AetherConfig, ProviderName
from aether_pilot.providers.anthropic_provider import AnthropicProvider
from aether_pilot.providers.base import BaseProvider, ProviderError, StepHistoryItem
from aether_pilot.providers.gemini import GeminiProvider
from aether_pilot.providers.gemini_live import GeminiLiveSession, LiveSessionConfig
from aether_pilot.providers.ollama import OllamaProvider
from aether_pilot.providers.openai_provider import OpenAIProvider
from aether_pilot.providers.openrouter import OpenRouterProvider


def create_provider(config: AetherConfig) -> BaseProvider:
    """Instantiate the configured multimodal AI provider with timeout & retry settings."""
    key = config.active_api_key()
    model = config.model
    timeout = config.request_timeout_seconds
    retries = config.max_retries

    if config.provider == ProviderName.GEMINI:
        return GeminiProvider(api_key=key, model=model, timeout=timeout, max_retries=retries)
    if config.provider == ProviderName.OPENAI:
        return OpenAIProvider(api_key=key, model=model, timeout=timeout, max_retries=retries)
    if config.provider == ProviderName.ANTHROPIC:
        return AnthropicProvider(api_key=key, model=model, timeout=timeout, max_retries=retries)
    if config.provider == ProviderName.OPENROUTER:
        return OpenRouterProvider(
            api_key=key,
            model=model,
            base_url=config.openrouter_base_url,
            timeout=timeout,
            max_retries=retries,
        )
    if config.provider == ProviderName.OLLAMA:
        return OllamaProvider(
            model=model,
            base_url=config.ollama_base_url,
            timeout=max(timeout, 90.0),
            max_retries=min(retries, 1),
        )
    raise ProviderError(f"Unsupported provider: {config.provider}")


__all__ = [
    "BaseProvider",
    "ProviderError",
    "StepHistoryItem",
    "GeminiProvider",
    "GeminiLiveSession",
    "LiveSessionConfig",
    "OpenAIProvider",
    "AnthropicProvider",
    "OpenRouterProvider",
    "OllamaProvider",
    "create_provider",
]
