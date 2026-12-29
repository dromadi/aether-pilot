"""Headless AI provider connectivity probe for Aether Pilot's First-Run Setup Wizard.

Pure Python + httpx (no PySide6 dependency) so it can be unit-tested cleanly in CI.
"""

from __future__ import annotations

import asyncio
from typing import Optional

import httpx

from aether_pilot.audit_log import redact_secrets
from aether_pilot.config import AetherConfig, ProviderName
from aether_pilot.platform_utils import is_loopback_url


async def verify_provider_connection_async(
    config: AetherConfig,
    timeout: float = 8.0,
    transport: Optional[httpx.AsyncBaseTransport] = None,
) -> tuple[bool, str]:
    """Check whether the configured provider API key or local Ollama endpoint responds."""
    provider = config.provider
    key = config.active_api_key(provider)

    if config.requires_api_key(provider) and not key:
        return False, f"Please enter an API key for {provider.value}."

    try:
        local = provider == ProviderName.OLLAMA and is_loopback_url(config.ollama_base_url)
        async with httpx.AsyncClient(
            timeout=timeout, transport=transport, trust_env=not local
        ) as client:
            if provider == ProviderName.OLLAMA:
                url = f"{config.ollama_base_url.rstrip('/')}/api/tags"
                resp = await client.get(url)
                if resp.status_code != 200:
                    return False, redact_secrets(
                        f"Ollama returned HTTP {resp.status_code}: {resp.text[:200]}",
                        config.all_secrets(),
                    )
                data = resp.json()
                models = [
                    str(item.get("name", ""))
                    for item in (data.get("models") or [])
                    if isinstance(item, dict)
                ]
                target_model = config.model.strip()
                target_base = target_model.split(":", 1)[0]
                matched = any(
                    m == target_model or m.split(":", 1)[0] == target_base
                    for m in models
                    if m
                )
                if matched:
                    return True, f"Connected to Ollama — model '{target_model}' is ready!"
                return (
                    True,
                    f"Ollama is running! Pull model with: ollama pull {target_model}",
                )

            if provider == ProviderName.GEMINI:
                resp = await client.get(
                    "https://generativelanguage.googleapis.com/v1beta/models",
                    headers={"x-goog-api-key": key},
                )
                if resp.status_code == 200:
                    return True, "Gemini API key verified!"
            elif provider == ProviderName.OPENAI:
                resp = await client.get(
                    "https://api.openai.com/v1/models",
                    headers={"Authorization": f"Bearer {key}"},
                )
                if resp.status_code == 200:
                    return True, "OpenAI API key verified!"
            elif provider == ProviderName.ANTHROPIC:
                resp = await client.get(
                    "https://api.anthropic.com/v1/models",
                    headers={
                        "x-api-key": key,
                        "anthropic-version": "2023-06-01",
                    },
                )
                if resp.status_code == 200:
                    return True, "Anthropic API key verified!"
            elif provider == ProviderName.OPENROUTER:
                url = f"{config.openrouter_base_url.rstrip('/')}/key"
                resp = await client.get(
                    url,
                    headers={"Authorization": f"Bearer {key}"},
                )
                if resp.status_code == 200:
                    return True, "OpenRouter API key verified!"
            else:
                return False, f"Unsupported provider: {provider.value}"

            safe_err = redact_secrets(
                f"{provider.value} check failed (HTTP {resp.status_code}): {resp.text[:220]}",
                config.all_secrets(),
            )
            return False, safe_err
    except Exception as exc:
        safe_exc = redact_secrets(f"Connection failed: {exc}", config.all_secrets())
        return False, safe_exc


def verify_provider_connection(
    config: AetherConfig,
    timeout: float = 8.0,
) -> tuple[bool, str]:
    """Synchronous wrapper around verify_provider_connection_async."""
    return asyncio.run(verify_provider_connection_async(config, timeout=timeout))
