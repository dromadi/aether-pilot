"""Platform and frozen-binary helper utilities for Aether Pilot."""

from __future__ import annotations

import os
import subprocess
import sys
from typing import Any
from urllib.parse import urlparse


def is_frozen_app() -> bool:
    """Return True when running inside a PyInstaller or frozen standalone bundle."""
    return bool(getattr(sys, "frozen", False))


_API_KEY_VARIABLES = {
    "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY",
}  # fmt: skip


def child_env() -> dict[str, str]:
    """The environment for every program we start: without the API keys."""
    return {name: value for name, value in os.environ.items() if name not in _API_KEY_VARIABLES}


def windows_no_window_kwargs() -> dict[str, int]:
    """Return subprocess kwargs suppressing console windows on Windows GUI builds."""
    if os.name == "nt":
        return {"creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))}
    return {}


def import_pyautogui() -> Any:
    """Import pyautogui without its MouseInfo extra, which ends the whole program on Linux
    where tkinter is missing."""
    sys.modules.setdefault("mouseinfo", None)  # type: ignore[arg-type]
    import pyautogui

    return pyautogui


def is_loopback_url(url: str) -> bool:
    """True for a server on this machine, which must never be reached through a proxy."""
    return urlparse(url).hostname in ("localhost", "127.0.0.1", "::1")
