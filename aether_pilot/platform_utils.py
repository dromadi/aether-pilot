"""Platform and frozen-binary helper utilities for Aether Pilot."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
from collections.abc import Awaitable
from typing import Any, TypeVar
from urllib.parse import urlparse

_T = TypeVar("_T")


def is_frozen_app() -> bool:
    """Return True when running inside a PyInstaller or frozen standalone bundle."""
    return bool(getattr(sys, "frozen", False))


_API_KEY_VARIABLES = {
    "GEMINI_API_KEY", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "OPENROUTER_API_KEY",
}  # fmt: skip


def child_env() -> dict[str, str]:
    """The environment for every program we start: without the API keys."""
    return {name: value for name, value in os.environ.items() if name not in _API_KEY_VARIABLES}


async def within(awaitable: Awaitable[_T], seconds: float) -> _T:
    """asyncio.wait_for, which on Python 3.10 and 3.11 can lose a cancellation such as Stop.

    It does so when the awaited thing finishes at the same moment, so a loop around it goes on.
    """
    task = asyncio.ensure_future(awaitable)
    try:
        await asyncio.wait({task}, timeout=seconds)
        if not task.done():
            raise asyncio.TimeoutError
        return task.result()
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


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
