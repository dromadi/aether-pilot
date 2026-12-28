"""Base interface, system prompt, and JSON plan parser for Aether Pilot providers."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any

from aether_pilot.actions import AgentPlan, DoneAction, parse_action
from aether_pilot.screen import ScreenFrame


@dataclass
class StepHistoryItem:
    step: int
    thought: str
    actions_summary: list[str]
    observation: str = ""


def build_system_prompt(
    custom_instructions: str = "",
    allow_shell: bool = False,
    mcp_tools_doc: str = "",
) -> str:
    shell_doc = (
        '- {"type": "run_shell", "command": "...", "reason": "..."}  # Fast shell command when quicker than clicking\n'
        if allow_shell
        else ""
    )
    mcp_doc = (
        '- {"type": "call_mcp", "server": "<server>", "tool": "<tool>", "arguments": {...}}  # Call connected MCP tool\n'
        if mcp_tools_doc.strip()
        else ""
    )
    mcp_section = f"\nCONNECTED MCP TOOLS:\n{mcp_tools_doc.strip()}\n" if mcp_tools_doc.strip() else ""
    extra = f"\nUser custom instructions:\n{custom_instructions.strip()}\n" if custom_instructions.strip() else ""

    return f"""You are Aether Pilot, a fast, accurate real-time desktop & mobile computer-use agent.
You see the user's live screen and control their input, overlay, and tools to complete their goal.

COORDINATE SYSTEM:
- All (x, y) coordinates are normalized integers from 0 to 1000.
- (0, 0) is the top-left corner of the screen; (1000, 1000) is the bottom-right corner.
- Always aim for the center of the target UI button, text field, or icon.

AVAILABLE ACTIONS (return 1 to 3 cohesive actions per step):
- {{"type": "click", "x": 500, "y": 300, "label": "Short name of target"}}
- {{"type": "double_click", "x": 500, "y": 300, "label": "Short name"}}
- {{"type": "right_click", "x": 500, "y": 300, "label": "Short name"}}
- {{"type": "move", "x": 500, "y": 300}}
- {{"type": "drag", "start_x": 100, "start_y": 100, "end_x": 400, "end_y": 400, "label": "..."}}
- {{"type": "type", "text": "hello world", "press_enter": true}}
- {{"type": "press_key", "key": "enter"}}  (enter, tab, escape, backspace, delete, up, down, left, right, space)
- {{"type": "hotkey", "keys": ["ctrl", "l"]}}  (use "command" on macOS, "ctrl" on Windows/Linux)
- {{"type": "scroll", "direction": "down", "amount": 500, "x": 500, "y": 500}}
- {{"type": "wait", "seconds": 1.0, "reason": "Waiting for page to load"}}
- {{"type": "annotate", "kind": "box"|"pointer"|"note", "x": 500, "y": 300, "width": 160, "height": 60, "text": "Guidance", "color": "#38BDF8"}}
- {{"type": "clear_annotations"}}
{shell_doc}{mcp_doc}- {{"type": "ask_user", "question": "Ask when credentials, choice, or confirmation is needed"}}
- {{"type": "done", "summary": "Short summary of what was completed"}}

RULES:
1. Respond with ONLY a valid JSON object matching:
   {{"thought": "...", "spoken_reply": "...", "actions": [ ... ]}}
2. Keep "spoken_reply" short (1 concise sentence in the same language the user used) so it reads nicely on the HUD.
3. Always provide a truthful, descriptive "label" on clicks (e.g. "Delete button", "Send email", "Search bar") so safety guardrails can protect the user.
4. If the user asks you to point something out or explain the screen without clicking, use "annotate" + "done".
5. Never invent passwords, payment details, or private data — use "ask_user" instead.
6. When the goal is visibly achieved on screen, emit {{"type": "done", "summary": "..."}}.
{mcp_section}{extra}""".strip()


def build_user_prompt(
    goal: str,
    history: list[StepHistoryItem],
    steering_notes: list[str],
    monitor_width: int,
    monitor_height: int,
) -> str:
    lines = [
        f"USER GOAL: {goal}",
        f"SCREEN RESOLUTION: {monitor_width}x{monitor_height} (remember: output normalized 0..1000 coordinates).",
    ]
    if steering_notes:
        lines.append("\nLIVE USER REDIRECTIONS (highest priority):")
        for note in steering_notes:
            lines.append(f"- {note}")

    if history:
        lines.append("\nRECENT STEPS:")
        for item in history[-8:]:
            acts = "; ".join(item.actions_summary)
            obs = f" | result: {item.observation}" if item.observation else ""
            lines.append(f"Step {item.step}: {acts}{obs}")

    lines.append("\nInspect the current screenshot and return the next JSON plan.")
    return "\n".join(lines)


def _extract_json_blob(text: str) -> dict[str, Any]:
    """Extract the first valid JSON object from raw LLM output."""
    cleaned = text.strip()
    # Strip markdown code fences if present
    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, re.DOTALL)
    if fence_match:
        cleaned = fence_match.group(1)
    else:
        start = cleaned.find("{")
        end = cleaned.rfind("}")
        if start != -1 and end != -1 and end > start:
            cleaned = cleaned[start : end + 1]

    parsed = json.loads(cleaned)
    if not isinstance(parsed, dict):
        raise ValueError("Expected top-level JSON object from model.")
    return parsed


def extract_plan_from_text(raw_text: str) -> AgentPlan:
    """Parse raw model text output into a validated AgentPlan."""
    data = _extract_json_blob(raw_text)
    raw_actions = data.get("actions") or []
    parsed_actions = []
    for item in raw_actions:
        if isinstance(item, dict):
            parsed_actions.append(parse_action(item))

    if not parsed_actions and data.get("spoken_reply"):
        parsed_actions.append(DoneAction(summary=str(data["spoken_reply"])))

    return AgentPlan(
        thought=str(data.get("thought", "")),
        spoken_reply=str(data.get("spoken_reply", "")),
        actions=parsed_actions,
    )


class ProviderError(RuntimeError):
    """Raised when an AI provider request fails."""


class BaseProvider(ABC):
    """Abstract base class for all Aether Pilot multimodal AI providers."""

    name: str = "base"

    def __init__(self, api_key: str, model: str, timeout: float = 45.0) -> None:
        self.api_key = api_key.strip()
        self.model = model.strip()
        self.timeout = timeout

    def _require_key(self) -> None:
        if not self.api_key:
            raise ProviderError(
                f"Missing API key for provider '{self.name}'. "
                "Add it in Settings or your .env file."
            )

    @abstractmethod
    async def plan_step(
        self,
        goal: str,
        frame: ScreenFrame,
        history: list[StepHistoryItem],
        steering_notes: list[str] | None = None,
        custom_instructions: str = "",
        allow_shell: bool = False,
        mcp_tools_doc: str = "",
    ) -> AgentPlan:
        """Analyze the current screenshot and return the next AgentPlan."""
