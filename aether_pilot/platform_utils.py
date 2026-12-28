"""Platform and frozen-binary helper utilities for Aether Pilot."""

from __future__ import annotations

import os
import subprocess
import sys


def is_frozen_app() -> bool:
    """Return True when running inside a PyInstaller or frozen standalone bundle."""
    return bool(getattr(sys, "frozen", False))


def windows_no_window_kwargs() -> dict[str, int]:
    """Return subprocess kwargs suppressing console windows on Windows GUI builds."""
    if os.name == "nt":
        return {"creationflags": int(getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000))}
    return {}
