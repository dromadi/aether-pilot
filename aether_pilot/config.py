"""Configuration management for Aether Pilot.

Loads settings from (in ascending precedence):
1. Built-in defaults
2. User config file (~/.aether-pilot/config.json) stored with strict 0600 permissions
3. Environment variables / .env file
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from enum import Enum
from pathlib import Path
from typing import Optional

from dotenv import load_dotenv
from pydantic import BaseModel, Field, PrivateAttr, ValidationError

from aether_pilot.audit_log import enforce_private_permissions
from aether_pilot.platform_utils import is_frozen_app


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


class TTSBackend(str, Enum):
    OFF = "off"
    SYSTEM = "system"
    OPENAI = "openai"


class MCPServerConfig(BaseModel):
    """Configuration for a stdio Model Context Protocol (MCP) server."""

    name: str
    command: str
    args: list[str] = Field(default_factory=list)
    env: dict[str, str] = Field(default_factory=dict)
    enabled: bool = True


DEFAULT_MODELS: dict[ProviderName, str] = {
    ProviderName.GEMINI: "gemini-3.8-flash",
    ProviderName.OPENAI: "gpt-6-luna",
    ProviderName.ANTHROPIC: "claude-sonnet-5-6",
    ProviderName.OPENROUTER: "google/gemini-2.5-flash",
    ProviderName.OLLAMA: "qwen2.5vl:7b",
}

SUGGESTED_MODELS: dict[ProviderName, list[str]] = {
    ProviderName.GEMINI: [
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
    ],
    ProviderName.OPENAI: [
        "gpt-6-luna",
        "gpt-6.1-terra",
        "gpt-6.2-sol",
    ],
    ProviderName.ANTHROPIC: [
        "claude-sonnet-5-6",
        "claude-opus-5-6",
        "claude-haiku-5-5",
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


# Models already shut down by their vendor, mapped to a live one so saved configs keep working
RETIRED_MODELS: dict[str, str] = {
    "gemini-2.0-flash": "gemini-3.8-flash",
    "gemini-2.5-flash": "gemini-3.8-flash",
    "gemini-2.5-pro": "gemini-3.8-flash",
    "claude-sonnet-4-5": "claude-sonnet-5-6",
    "claude-opus-4-1": "claude-opus-5-6",
    "claude-3-7-sonnet-latest": "claude-sonnet-5-6",
}


UNREADABLE_CONFIG_NAME = "config.broken.json"


def default_config_path() -> Path:
    return Path.home() / ".aether-pilot" / "config.json"


def _env_files() -> list[Path]:
    """The `.env` files that belong to the user.

    Never the current folder: whoever made that folder could send the API key and the screen
    elsewhere with a proxy or server address of their own.
    """
    files = [Path.home() / ".aether-pilot" / ".env"]
    source = Path(__file__).resolve().parent.parent
    if not is_frozen_app() and (source / "pyproject.toml").is_file():
        files.insert(0, source / ".env")  # a source checkout, for development
    return files


class AetherConfig(BaseModel):
    """Runtime configuration for Aether Pilot."""

    provider: ProviderName = ProviderName.GEMINI
    model: str = DEFAULT_MODELS[ProviderName.GEMINI]

    # API Keys (BYOK) & local endpoints
    gemini_api_key: str = Field(default="", repr=False)
    openai_api_key: str = Field(default="", repr=False)
    anthropic_api_key: str = Field(default="", repr=False)
    openrouter_api_key: str = Field(default="", repr=False)
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    ollama_base_url: str = "http://localhost:11434"

    # Resilience & retry settings
    max_retries: int = Field(default=2, ge=0, le=5)
    request_timeout_seconds: float = Field(default=45.0, ge=5.0, le=180.0)

    # Target device, Accessibility, Browser CDP, OCR & capture settings
    target_mode: TargetMode = TargetMode.DESKTOP
    android_serial: str = ""
    action_speed: ActionSpeed = ActionSpeed.BALANCED
    monitor_index: int = Field(default=1, ge=1)
    capture_max_width: int = Field(default=1280, ge=320, le=3840)
    capture_jpeg_quality: int = Field(default=75, ge=30, le=95)
    enable_accessibility_tree: bool = True
    enable_browser_bridge: bool = True
    cdp_host: str = "127.0.0.1"
    cdp_port: int = Field(default=9222, ge=1024, le=65535)
    enable_ocr_context: bool = True
    max_steps_per_task: int = Field(default=40, ge=1, le=200)
    step_delay_seconds: float = Field(default=0.35, ge=0.05, le=5.0)

    # Safety, audit & human-in-the-loop settings
    confirm_risky_actions: bool = True
    click_approval_mode: bool = False  # Strict mode: approve every click with overlay preview
    allow_shell_tool: bool = False
    enable_audit_log: bool = True
    pause_on_mouse_takeover: bool = True
    mouse_takeover_threshold_px: int = Field(default=40, ge=5, le=500)
    double_esc_window_seconds: float = Field(default=1.0, ge=0.2, le=3.0)

    # MCP servers (optional)
    mcp_servers: list[MCPServerConfig] = Field(default_factory=list)

    # UI, voice STT & Jarvis TTS settings
    onboarding_completed: bool = False
    toggle_hotkey: str = "<ctrl>+<shift>+<space>"
    show_overlay_annotations: bool = True
    stt_backend: STTBackend = STTBackend.AUTO
    tts_backend: TTSBackend = TTSBackend.OFF
    whisper_model_size: str = "base"
    voice_language: str = "id"
    live_model: str = "gemini-live-1"
    live_headphones: bool = False  # the microphone cannot hear the agent, so do not remove echo
    custom_instructions: str = ""

    _was_unreadable: bool = PrivateAttr(default=False)  # the file, when these were loaded

    def all_secrets(self) -> tuple[str, ...]:
        return tuple(
            k.strip()
            for k in (
                self.gemini_api_key,
                self.openai_api_key,
                self.anthropic_api_key,
                self.openrouter_api_key,
            )
            if k and k.strip()
        )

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

    def needs_onboarding(self) -> bool:
        return (
            not self.onboarding_completed
            and self.requires_api_key()
            and not bool(self.active_api_key())
        )

    def speed_profile(self) -> dict[str, float]:
        """Return the pace of the active speed, in seconds.

        After an action the agent looks again once the screen has been still for `quiet`, or
        after `post_delay` if nothing moved at all.
        """
        if self.action_speed == ActionSpeed.DELIBERATE:
            return {"move_duration": 0.45, "type_interval": 0.04, "post_delay": 0.65, "quiet": 0.25}
        if self.action_speed == ActionSpeed.FAST:
            return {"move_duration": 0.08, "type_interval": 0.005, "post_delay": 0.12, "quiet": 0.08}
        return {"move_duration": 0.22, "type_interval": 0.015, "post_delay": 0.30, "quiet": 0.15}

    def save(self, path: Optional[Path] = None) -> Path:
        """Atomically persist config with strict 0600 owner-only file permissions."""
        target = path or default_config_path()
        target.parent.mkdir(parents=True, exist_ok=True)
        enforce_private_permissions(target.parent, is_dir=True)

        payload = json.dumps(self.model_dump(mode="json"), indent=2)
        fd, tmp_name = tempfile.mkstemp(
            prefix=".config-",
            suffix=".tmp",
            dir=str(target.parent),
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
            enforce_private_permissions(tmp_path, is_dir=False)
            os.replace(tmp_path, target)
            enforce_private_permissions(target, is_dir=False)
        finally:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
        return target

    @classmethod
    def load(cls, path: Optional[Path] = None, load_env: bool = True) -> AetherConfig:
        if load_env:
            for env_file in _env_files():
                load_dotenv(env_file, override=False)

        data: dict = {}
        unreadable = False
        target = path or default_config_path()
        if target.exists():
            enforce_private_permissions(target, is_dir=False)
            try:
                data = json.loads(target.read_text(encoding="utf-8-sig"))
            except OSError:
                pass
            except ValueError:
                data = None  # type: ignore[assignment]
            if not isinstance(data, dict):
                data, unreadable = {}, True
                # A typing mistake in the file must not cost the user the API keys in it
                with contextlib.suppress(OSError):
                    os.replace(target, target.with_name(UNREADABLE_CONFIG_NAME))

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
            "AETHER_TTS_BACKEND": "tts_backend",
            "AETHER_CDP_PORT": "cdp_port",
        }
        saved_provider = data.get("provider", ProviderName.GEMINI.value)
        for env_key, field_name in env_map.items():
            val = os.getenv(env_key)
            if val:
                data[field_name] = val

        # A saved model belongs to the saved provider; drop it if env switched provider
        if data.get("provider", saved_provider) != saved_provider and not os.getenv("AETHER_MODEL"):
            data.pop("model", None)

        # Ensure default model matches provider when provider overridden without model
        if "provider" in data and "model" not in data:
            try:
                prov = ProviderName(data["provider"])
                data["model"] = DEFAULT_MODELS[prov]
            except ValueError:
                pass

        if data.get("model") in RETIRED_MODELS:
            data["model"] = RETIRED_MODELS[data["model"]]

        # One bad value (hand edit, older version) must not keep the app from starting
        while True:
            try:
                config = cls.model_validate(data)
                config._was_unreadable = unreadable
                return config
            except ValidationError as exc:
                bad = {str(err["loc"][0]) for err in exc.errors() if err["loc"]} & data.keys()
                if not bad:
                    raise
                if "provider" in bad:
                    bad.add("model")  # it belongs to that provider
                for name in bad:
                    data.pop(name, None)
