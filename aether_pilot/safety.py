"""Safety guardrails for Aether Pilot.

Implements Skydive-inspired human-in-the-loop safety:
- Risk classification (SAFE / CONFIRM / BLOCKED) for UI & shell actions
- Double-Esc emergency stop detector (press Esc twice within 1 second)
- Mouse-takeover detector (pauses agent automatically if the user grabs the mouse)
"""

from __future__ import annotations

import math
import re
import time
from dataclasses import dataclass
from enum import Enum
from typing import Callable, Optional

from aether_pilot.actions import (
    ClickAction,
    DoubleClickAction,
    DragAction,
    HotkeyAction,
    PilotAction,
    RightClickAction,
    RunShellAction,
)


class RiskLevel(str, Enum):
    SAFE = "safe"
    CONFIRM = "confirm"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class SafetyVerdict:
    level: RiskLevel
    reason: str = ""


# Shell patterns that are unconditionally blocked
_BLOCKED_SHELL_PATTERNS = [
    re.compile(r"\brm\s+(-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r)\s+(/|\*|~)", re.IGNORECASE),
    re.compile(r"\b(mkfs|dd\s+if=|format\s+[a-z]:|shutdown|reboot|poweroff)\b", re.IGNORECASE),
    re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\};:"),  # fork bomb
]

# Shell patterns that require explicit human confirmation
_CONFIRM_SHELL_PATTERNS = [
    re.compile(r"\b(rm|del|rmdir|remove-item|sudo|chmod|chown|kill|taskkill|git\s+push)\b", re.IGNORECASE),
    re.compile(r"\b(curl|wget)\b.*\|\s*(sh|bash|zsh)", re.IGNORECASE),
]

# UI button/target labels that represent irreversible or sensitive actions
_RISKY_UI_KEYWORDS = (
    "delete",
    "remove",
    "erase",
    "destroy",
    "permanently",
    "send",
    "submit",
    "publish",
    "pay",
    "purchase",
    "checkout",
    "transfer",
    "confirm order",
    "place order",
    "format",
    "hapus",
    "kirim",
    "bayar",
    "belanja",
    "transfer",
)

# Risky keyboard shortcuts
_RISKY_HOTKEYS = {
    frozenset({"alt", "f4"}),
    frozenset({"cmd", "q"}),
    frozenset({"command", "q"}),
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"shift", "delete"}),
}


class SafetyPolicy:
    """Evaluates whether an action can run automatically, needs confirmation, or is blocked."""

    def __init__(
        self,
        confirm_risky_actions: bool = True,
        allow_shell_tool: bool = False,
        click_approval_mode: bool = False,
    ) -> None:
        self.confirm_risky_actions = confirm_risky_actions
        self.allow_shell_tool = allow_shell_tool
        self.click_approval_mode = click_approval_mode

    def evaluate(self, action: PilotAction) -> SafetyVerdict:
        if isinstance(action, RunShellAction):
            cmd = action.command.strip()
            for pat in _BLOCKED_SHELL_PATTERNS:
                if pat.search(cmd):
                    return SafetyVerdict(
                        RiskLevel.BLOCKED,
                        f"Destructive shell command blocked: {cmd}",
                    )
            if not self.allow_shell_tool:
                return SafetyVerdict(
                    RiskLevel.BLOCKED,
                    "Shell tool is disabled in settings. Enable 'Allow Shell Tool' to use it.",
                )
            if self.confirm_risky_actions:
                for pat in _CONFIRM_SHELL_PATTERNS:
                    if pat.search(cmd):
                        return SafetyVerdict(
                            RiskLevel.CONFIRM,
                            f"Shell command requires confirmation: {cmd}",
                        )
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Confirm running shell command: {cmd}",
                )
            return SafetyVerdict(RiskLevel.SAFE)

        # Strict Click Approval Mode (inspired by Valen-Team/open-skydive)
        if self.click_approval_mode and isinstance(
            action, (ClickAction, DoubleClickAction, RightClickAction, DragAction)
        ):
            target = action.label or f"({getattr(action, 'x', getattr(action, 'start_x', 0))}, {getattr(action, 'y', getattr(action, 'start_y', 0))})"
            return SafetyVerdict(
                RiskLevel.CONFIRM,
                f"Approve {action.type.value} on {target}",
            )

        if not self.confirm_risky_actions:
            return SafetyVerdict(RiskLevel.SAFE)

        if isinstance(action, (ClickAction, DoubleClickAction, RightClickAction)):
            label_lower = action.label.lower().strip()
            if label_lower:
                for kw in _RISKY_UI_KEYWORDS:
                    if kw in label_lower:
                        return SafetyVerdict(
                            RiskLevel.CONFIRM,
                            f"Potentially irreversible UI action: '{action.label}'",
                        )

        if isinstance(action, HotkeyAction):
            normalized = frozenset(k.lower().strip() for k in action.keys)
            if normalized in _RISKY_HOTKEYS:
                combo = "+".join(action.keys)
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Confirm potentially disruptive hotkey: {combo}",
                )

        return SafetyVerdict(RiskLevel.SAFE)


class DoubleEscDetector:
    """Detects pressing Escape twice within a short window (default 1.0s)."""

    def __init__(
        self,
        window_seconds: float = 1.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.window_seconds = window_seconds
        self._clock = clock
        self._last_esc_ts: Optional[float] = None

    def register_esc(self) -> bool:
        """Record an Esc keypress. Returns True if double-Esc triggered."""
        now = self._clock()
        if self._last_esc_ts is not None and (now - self._last_esc_ts) <= self.window_seconds:
            self._last_esc_ts = None
            return True
        self._last_esc_ts = now
        return False

    def reset(self) -> None:
        self._last_esc_ts = None


class MouseTakeoverDetector:
    """Detects when the human user moves the mouse away from the agent's cursor."""

    def __init__(self, threshold_px: int = 40) -> None:
        self.threshold_px = max(5, threshold_px)
        self._expected_pos: Optional[tuple[int, int]] = None

    def record_agent_position(self, x: int, y: int) -> None:
        self._expected_pos = (int(x), int(y))

    def check_takeover(self, current_x: int, current_y: int) -> bool:
        """Return True if the physical cursor moved beyond threshold_px from expected."""
        if self._expected_pos is None:
            return False
        dx = current_x - self._expected_pos[0]
        dy = current_y - self._expected_pos[1]
        return math.hypot(dx, dy) > self.threshold_px

    def reset(self) -> None:
        self._expected_pos = None
