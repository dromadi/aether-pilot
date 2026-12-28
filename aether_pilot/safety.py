"""Safety guardrails for Aether Pilot v2.0.

Implements Skydive-inspired human-in-the-loop safety:
- Risk classification (SAFE / CONFIRM / BLOCKED) across Vision UI, Native Accessibility
  UI, Browser CDP DOM, Hotkey, Shell, MCP, and Type actions
- Ground-truth OS Accessibility / DOM label verification (defeating spoofed LLM labels)
- Unsafe browser URL scheme blocking (`javascript:`, `file://`, `data:`)
- Double-Esc emergency stop & Mouse-takeover detector
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from typing import Optional

from aether_pilot.actions import (
    BrowserClickAction,
    BrowserNavigateAction,
    BrowserTypeAction,
    CallMCPAction,
    ClickAction,
    ClickElementAction,
    ClipboardAction,
    DoubleClickAction,
    DragAction,
    HotkeyAction,
    LongPressAction,
    PilotAction,
    RightClickAction,
    RunShellAction,
    TypeAction,
    TypeElementAction,
    canonical_key,
)
from aether_pilot.browser_bridge import BrowserBridgeError, validate_browser_url


class RiskLevel(str, Enum):
    SAFE = "safe"
    CONFIRM = "confirm"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class SafetyVerdict:
    level: RiskLevel
    reason: str = ""


# Shell patterns that are unconditionally blocked (destructive OS/disk wipes & secret theft)
_DESTRUCTIVE_PATTERNS = [
    re.compile(
        r"\brm\b(?=.*(?:-[a-zA-Z]*r|--recursive))(?=.*(?:-[a-zA-Z]*f|--force)).*(?:\s/(?:\s|$|[a-z]+)|--no-preserve-root|\s~|\s\*)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:(?:mkfs(?:\.[a-z0-9]+)?|wipefs|format-volume|cipher\s+/w|init\s+[06])\b"
        r"|dd\s+(?:\w+=\S+\s+)*if=|format\s+[a-z]:(?=\s*(?:/|$)))",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(?:rd|rmdir)(?:\s+/[sq]){2}\s+[a-z]:(?:\\|\s|$)",
        re.IGNORECASE,
    ),
    re.compile(
        r"\.aether-pilot[/\\]config\.json",
        re.IGNORECASE,
    ),
    re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\};:"),  # fork bomb
]

_POWER_WORDS = r"(?:shutdown|reboot|poweroff|halt)(?:\.exe)?"

# `run_shell` commands: any mention of a power command is blocked
_BLOCKED_SHELL_PATTERNS = [
    *_DESTRUCTIVE_PATTERNS,
    re.compile(rf"\b{_POWER_WORDS}\b", re.IGNORECASE),
]

# Typed text may be ordinary prose ("unit 3 shutdown schedule"), so power words are
# blocked only where they read as a command: with a flag, or standing alone.
_BLOCKED_TYPED_PATTERNS = [
    *_DESTRUCTIVE_PATTERNS,
    re.compile(rf"\b{_POWER_WORDS}\s+(?:--?[a-z]|/[a-z]\b|now\b|\+\d)", re.IGNORECASE),
    re.compile(
        rf"(?:^|[;&|\n]|\b(?:sudo|doas|systemctl|cmd(?:\.exe)?\s+/c|-c|-command)\s+[\"']?)"
        rf"\s*{_POWER_WORDS}\s*(?:$|[;&|\n\"'])",
        re.IGNORECASE,
    ),
]

# Shell patterns that require explicit human confirmation
_CONFIRM_SHELL_PATTERNS = [
    re.compile(
        r"\b(rm|del|rmdir|remove-item|sudo|su|chmod|chown|kill|pkill|taskkill|git\s+push|git\s+reset|reg\s+delete)\b",
        re.IGNORECASE,
    ),
    re.compile(
        r"\b(curl|wget|Invoke-WebRequest)\b.*\|\s*(sh|bash|zsh|pwsh|powershell)",
        re.IGNORECASE,
    ),
]

# UI button/target labels that represent irreversible or sensitive actions
_RISKY_UI_KEYWORDS = (
    "delete",
    "remove",
    "erase",
    "destroy",
    "permanently",
    "uninstall",
    "revoke",
    "send",
    "submit",
    "publish",
    "deploy",
    "purchase",
    "checkout",
    "transfer",
    "confirm order",
    "place order",
    "factory reset",
    "hapus",
    "kirim",
    "bayar",
    "belanja",
    "publikasikan",
)

# Short keywords matched as whole words so "Information" or "Payload" is not flagged
_RISKY_UI_WORDS_RE = re.compile(r"\b(?:pay|format)\b", re.IGNORECASE)


def _is_risky_label(label: str) -> bool:
    lowered = label.lower()
    return any(kw in lowered for kw in _RISKY_UI_KEYWORDS) or bool(
        _RISKY_UI_WORDS_RE.search(lowered)
    )


# Mutating / sensitive MCP tool name prefixes or substrings requiring confirmation
_RISKY_MCP_KEYWORDS = (
    "delete",
    "remove",
    "drop",
    "destroy",
    "write",
    "create",
    "update",
    "edit",
    "move",
    "rename",
    "exec",
    "shell",
    "run_command",
    "send",
    "publish",
    "merge",
    "push",
    "transfer",
    "pay",
)

# Risky keyboard shortcuts
_RISKY_HOTKEYS = {
    frozenset({"alt", "f4"}),
    frozenset({"cmd", "q"}),
    frozenset({"command", "q"}),
    frozenset({"ctrl", "alt", "delete"}),
    frozenset({"shift", "delete"}),
    frozenset({"command", "backspace"}),
    frozenset({"cmd", "backspace"}),
    frozenset({"command", "option", "backspace"}),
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

    def evaluate(self, action: PilotAction, resolved_label: str = "") -> SafetyVerdict:
        """Evaluate an action, checking both model-claimed label and ground-truth OS/DOM label."""
        # 1. Shell commands: always check unconditional blocklist first
        if isinstance(action, RunShellAction):
            cmd = action.command.strip()
            for pat in _BLOCKED_SHELL_PATTERNS:
                if pat.search(cmd):
                    return SafetyVerdict(
                        RiskLevel.BLOCKED,
                        f"Destructive or restricted shell command blocked: {cmd}",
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

        # 2. Browser navigation URL validation (`javascript:`, `file://`, `data:` blocked)
        if isinstance(action, BrowserNavigateAction):
            try:
                validate_browser_url(action.url)
            except BrowserBridgeError as exc:
                return SafetyVerdict(RiskLevel.BLOCKED, str(exc))
            return SafetyVerdict(RiskLevel.SAFE)

        # 3. Prevent typing or pasting destructive payloads
        if isinstance(
            action, (TypeAction, TypeElementAction, BrowserTypeAction, ClipboardAction)
        ):
            for pat in _BLOCKED_TYPED_PATTERNS:
                if pat.search(action.text):
                    return SafetyVerdict(
                        RiskLevel.BLOCKED,
                        "Blocked typing destructive/restricted command text.",
                    )
            # A newline submits a line in a terminal exactly like press_enter does
            submits = getattr(action, "press_enter", False) or "\n" in action.text
            if self.confirm_risky_actions and submits:
                for pat in _CONFIRM_SHELL_PATTERNS:
                    if pat.search(action.text):
                        return SafetyVerdict(
                            RiskLevel.CONFIRM,
                            f"Confirm typing & executing command-like text: {action.text[:80]}",
                        )

        # 4. MCP tool calls: confirm mutating/destructive external tools
        if isinstance(action, CallMCPAction) and self.confirm_risky_actions:
            tool_lower = action.tool.lower().strip()
            for kw in _RISKY_MCP_KEYWORDS:
                if kw in tool_lower:
                    return SafetyVerdict(
                        RiskLevel.CONFIRM,
                        f"Confirm MCP tool call '{action.server}.{action.tool}'",
                    )

        # Combine model label + real OS/Accessibility/DOM resolved label so spoofed labels fail closed
        claimed_label = getattr(action, "label", "") or ""
        effective_display = resolved_label or claimed_label
        selector = getattr(action, "selector", "") or ""
        combined_label_lower = f"{claimed_label} {resolved_label} {selector}".lower().strip()
        effective_display = effective_display or selector

        # 5. Strict Click Approval Mode
        if self.click_approval_mode and isinstance(
            action,
            (
                ClickAction,
                DoubleClickAction,
                RightClickAction,
                LongPressAction,
                DragAction,
                ClickElementAction,
                BrowserClickAction,
            ),
        ):
            target = effective_display or self._fallback_target_desc(action)
            return SafetyVerdict(
                RiskLevel.CONFIRM,
                f"Approve {action.type.value} on {target}",
            )

        if not self.confirm_risky_actions:
            return SafetyVerdict(RiskLevel.SAFE)

        # 6. Risky UI / Accessibility / Browser DOM click or submit targets
        if isinstance(
            action,
            (
                ClickAction,
                DoubleClickAction,
                RightClickAction,
                LongPressAction,
                ClickElementAction,
                TypeElementAction,
                BrowserClickAction,
                BrowserTypeAction,
            ),
        ):
            # For TypeElement/BrowserType, only flag label if press_enter submits it
            check_label = not isinstance(action, (TypeElementAction, BrowserTypeAction)) or action.press_enter
            if check_label and _is_risky_label(combined_label_lower):
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Potentially irreversible UI action: '{effective_display}'",
                )

            # A click nobody can name (no model label, no OS/DOM label) fails closed
            if not combined_label_lower and not isinstance(
                action, (TypeElementAction, BrowserTypeAction)
            ):
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Unidentified click target: {self._fallback_target_desc(action)}",
                )

        # 7. Risky keyboard shortcuts
        if isinstance(action, HotkeyAction):
            normalized = frozenset(canonical_key(k) for k in action.keys)
            if normalized in _RISKY_HOTKEYS:
                combo = "+".join(action.keys)
                return SafetyVerdict(
                    RiskLevel.CONFIRM,
                    f"Confirm potentially disruptive hotkey: {combo}",
                )

        return SafetyVerdict(RiskLevel.SAFE)

    @staticmethod
    def _fallback_target_desc(action: PilotAction) -> str:
        if isinstance(action, ClickElementAction):
            return f"element #{action.element_id}"
        if isinstance(action, BrowserClickAction):
            return f"dom #{action.dom_id}" if action.dom_id else (action.selector or "DOM element")
        x = getattr(action, "x", getattr(action, "start_x", 0))
        y = getattr(action, "y", getattr(action, "start_y", 0))
        return f"({x}, {y})"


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
