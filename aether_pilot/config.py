"""Configuration management for Aether Pilot.

Loads settings from (in ascending precedence):
1. Built-in defaults
2. User config file (~/.aether-pilot/config.json)
3. Environment variables / .env file
"""

from __future__ import annotations

import json
import os
from enum import Enum
from pathlib import Path
from typing import Dict, Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field


class ProviderName(str, Enum):
    GEMINI = "gemini"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    OPENROUTER = "openrouter"
    OLLAMA = "ollama"


class ActionSpeed(str, Enum):
    DELIBERATE = "deliberate"  # Slower, easy to follow along
    BALANCED = "balanced"      # Default smooth speed
    FAST = "fast"              # Maximum execution speed


class TargetMode(str, Enum):
    DESKTOP = "desktop"
    ANDROID = "android"


class STTBackend(str, Enum):
    AUTO = "auto"
    LOCAL_WHISPER = "local_whisper"
    GEMINI = "gemini"
    OPENAI = "openai"


class MCPServerConfig(BaseModel):
    """Configuration for a stdio Model Context Protocol (MCP) server."""

    name: str
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True


DEFAULT_MODELS: Dict[ProviderName, str] = {
    ProviderName.GEMINI: "gemini-2.5-flash",
    ProviderName.OPENAI: "gpt-4o",
    ProviderName.ANTHROPIC: "claude-sonnet-4-5",
    ProviderName.OPENROUTER: "google/gemini-2.5-flash",
    ProviderName.OLLAMA: "qwen2.5vl:7b",
}

SUGGESTED_MODELS: Dict[ProviderName, list[str]] = {
    ProviderName.GEMINI: [
        "gemini-2.5-flash",
        "gemini-2.5-pro",
        "gemini-2.0-flash",
    ],
    ProviderName.OPENAI: [
        "gpt-4o",
        "gpt-4.1",
        "gpt-4.1-mini",
    ],
    ProviderName.ANTHROPIC: [
        "claude-sonnet-4-5",
        "claude-opus-4-1",
        "claude-3-7-sonnet-latest",
    ],
    ProviderName.OPENROUTER: [
        "google/gemini-2.5-flash",
        "anthropic/claude-sonnet-4.5",
        "openai/gpt-4o",
        "qwen/qwen2.5-vl-72b-instruct",
    ],
    ProviderName.OLLAMA: [
        "qwen2.5vl:7b",
        "qwen2.5vl:32b",
        "llama3.2-vision:11b",
        "gemma3:12b",
        "llava:13b",
    ],
}


def default_config_path() -> Path:
    return Path.home() / ".aether-pilot" / "config.json"


class AetherConfig(BaseModel):
    """Runtime configuration for Aether Pilot."""

    provider: ProviderName = ProviderName.GEMINI
    model: str = DEFAULT_MODELS[ProviderName.GEMINI]

    # API Keys (BYOK) & local endpoints
    gemini_api_key: str = ""
    openai_api_key: str = ""
    anthropic_api_key: str = ""
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    ollama_base_url: str = "http://localhost:11434"

    # Target device & capture settings
    target_mode: TargetMode = TargetMode.DESKTOP
    android_serial: str = ""
    action_speed: ActionSpeed = ActionSpeed.BALANCED
    monitor_index: int = 1
    capture_max_width: int = 1280
    capture_jpeg_quality: int = 75
    max_steps_per_task: int = 40
    step_delay_seconds: float = 0.35

    # Safety & human-in-the-loop settings
    confirm_risky_actions: bool = True
    click_approval_mode: bool = False  # Strict mode: approve every click with overlay preview
    allow_shell_tool: bool = False
    pause_on_mouse_takeover: bool = True
    mouse_takeover_threshold_px: int = 40
    double_esc_window_seconds: float = 1.0

    # MCP servers (optional)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)

    # UI & voice settings
    toggle_hotkey: str = "<ctrl>+<shift>+<space>"
    show_overlay_annotations: bool = True
    stt_backend: STTBackend = STTBackend.AUTO
    whisper_model_size: str = "base"
    voice_language: str = "id"
    custom_instructions: str = ""

    def active_api_key(self, provider: Optional[ProviderName] = None) -> str:
        target = provider or self.provider
        mapping = {
            ProviderName.GEMINI: self.gemini_api_key,
            ProviderName.OPENAI: self.openai_api_key,
            ProviderName.ANTHROPIC: self.anthropic_api_key,
            ProviderName.OPENROUTER: self.openrouter_api_key,
            ProviderName.OLLAMA: "local",
        }
        return mapping[target].strip()

    def requires_api_key(self, provider: Optional[ProviderName] = None) -> bool:
        target = provider or self.provider
        return target != ProviderName.OLLAMA

    def speed_profile(self) -> dict[str, float]:
        """Return cursor duration and post-action pause for the active speed."""
        if self.action_speed == ActionSpeed.DELIBERATE:
            return {"move_duration": 0.45, "type_interval": 0.04, "post_delay": 0.65}
        if self.action_speed == ActionSpeed.FAST:
            return {"move_duration": 0.08, "type_interval": 0.005, "post_delay": 0.12}
        return {"move_duration": 0.22, "type_interval": 0.015, "post_delay": 0.30}

    def save(self, path: Optional[Path] = None) -> Path:
        target = path or default_config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(self.model_dump(mode="json"), indent=2),
            encoding="utf-8",
        )
        return target

    @classmethod
    def load(cls, path: Optional[Path] = None, load_env: bool = True) -> "AetherConfig":
        if load_env:
            load_dotenv(override=False)

        data: dict = {}
        target = path or default_config_path()
        if target.exists():
            try:
                data = json.loads(target.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                data = {}

        # Overlay environment variables if present
        env_map = {
            "GEMINI_API_KEY": "gemini_api_key",
            "OPENAI_API_KEY": "openai_api_key",
            "ANTHROPIC_API_KEY": "anthropic_api_key",
            "OPENROUTER_API_KEY": "openrouter_api_key",
            "OLLAMA_BASE_URL": "ollama_base_url",
            "AETHER_PROVIDER": "provider",
            "AETHER_MODEL": "model",
            "AETHER_ACTION_SPEED": "action_speed",
            "AETHER_TARGET_MODE": "target_mode",
            "AETHER_STT_BACKEND": "stt_backend",
        }
        for env_key, field_name in env_map.items():
            val = os.getenv(env_key)
            if val:
                data[field_name] = val

        # Ensure default model matches provider when provider overridden without model
        if "provider" in data and "model" not in data:
            try:
                prov = ProviderName(data["provider"])
                data["model"] = DEFAULT_MODELS[prov]
            except ValueError:
                pass

        return cls.model_validate(data)
