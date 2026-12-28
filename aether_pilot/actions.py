"""Typed action schema for Aether Pilot's computer-use & overlay engine.

All screen coordinates emitted by AI models use a normalized 0..1000 grid
(where (0, 0) is top-left and (1000, 1000) is bottom-right of the active monitor).
This makes every vision model resolution-independent across Retina/4K/1080p displays.
"""

from __future__ import annotations

from enum import Enum
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator


class ActionType(str, Enum):
    CLICK = "click"
    DOUBLE_CLICK = "double_click"
    RIGHT_CLICK = "right_click"
    MOVE = "move"
    DRAG = "drag"
    TYPE = "type"
    PRESS_KEY = "press_key"
    HOTKEY = "hotkey"
    SCROLL = "scroll"
    WAIT = "wait"
    ANNOTATE = "annotate"
    CLEAR_ANNOTATIONS = "clear_annotations"
    RUN_SHELL = "run_shell"
    CALL_MCP = "call_mcp"
    ASK_USER = "ask_user"
    DONE = "done"


def _clamp_norm(value: int) -> int:
    return max(0, min(1000, int(value)))


class ClickAction(BaseModel):
    type: Literal[ActionType.CLICK] = ActionType.CLICK
    x: int = Field(..., description="Normalized X coordinate (0..1000)")
    y: int = Field(..., description="Normalized Y coordinate (0..1000)")
    label: str = Field(default="", description="Short description of the UI target")

    @field_validator("x", "y")
    @classmethod
    def clamp(cls, v: int) -> int:
        return _clamp_norm(v)


class DoubleClickAction(BaseModel):
    type: Literal[ActionType.DOUBLE_CLICK] = ActionType.DOUBLE_CLICK
    x: int
    y: int
    label: str = ""

    @field_validator("x", "y")
    @classmethod
    def clamp(cls, v: int) -> int:
        return _clamp_norm(v)


class RightClickAction(BaseModel):
    type: Literal[ActionType.RIGHT_CLICK] = ActionType.RIGHT_CLICK
    x: int
    y: int
    label: str = ""

    @field_validator("x", "y")
    @classmethod
    def clamp(cls, v: int) -> int:
        return _clamp_norm(v)


class MoveAction(BaseModel):
    type: Literal[ActionType.MOVE] = ActionType.MOVE
    x: int
    y: int

    @field_validator("x", "y")
    @classmethod
    def clamp(cls, v: int) -> int:
        return _clamp_norm(v)


class DragAction(BaseModel):
    type: Literal[ActionType.DRAG] = ActionType.DRAG
    start_x: int
    start_y: int
    end_x: int
    end_y: int
    label: str = ""

    @field_validator("start_x", "start_y", "end_x", "end_y")
    @classmethod
    def clamp(cls, v: int) -> int:
        return _clamp_norm(v)


class TypeAction(BaseModel):
    type: Literal[ActionType.TYPE] = ActionType.TYPE
    text: str = Field(..., description="Text to type at the current cursor focus")
    press_enter: bool = Field(default=False, description="Press Enter after typing")


class PressKeyAction(BaseModel):
    type: Literal[ActionType.PRESS_KEY] = ActionType.PRESS_KEY
    key: str = Field(..., description="Single key name (e.g., enter, tab, escape, backspace, up)")


class HotkeyAction(BaseModel):
    type: Literal[ActionType.HOTKEY] = ActionType.HOTKEY
    keys: list[str] = Field(..., min_length=1, description="Key combination, e.g. ['ctrl', 'c']")


class ScrollAction(BaseModel):
    type: Literal[ActionType.SCROLL] = ActionType.SCROLL
    direction: Literal["up", "down", "left", "right"] = "down"
    amount: int = Field(default=400, ge=10, le=3000)
    x: Optional[int] = None
    y: Optional[int] = None

    @field_validator("x", "y")
    @classmethod
    def clamp_opt(cls, v: Optional[int]) -> Optional[int]:
        return None if v is None else _clamp_norm(v)


class WaitAction(BaseModel):
    type: Literal[ActionType.WAIT] = ActionType.WAIT
    seconds: float = Field(default=1.0, ge=0.1, le=15.0)
    reason: str = ""


class AnnotateAction(BaseModel):
    """Draw on-screen visual guidance (highlight box, pointer, or floating note)."""

    type: Literal[ActionType.ANNOTATE] = ActionType.ANNOTATE
    kind: Literal["box", "pointer", "note"] = "box"
    x: int
    y: int
    width: int = 120
    height: int = 60
    text: str = ""
    color: str = "#38BDF8"  # Cyan accent by default

    @field_validator("x", "y", "width", "height")
    @classmethod
    def clamp(cls, v: int) -> int:
        return _clamp_norm(v)


class ClearAnnotationsAction(BaseModel):
    type: Literal[ActionType.CLEAR_ANNOTATIONS] = ActionType.CLEAR_ANNOTATIONS


class RunShellAction(BaseModel):
    """Optional hybrid power-tool: run a quick shell command instead of slow clicking."""

    type: Literal[ActionType.RUN_SHELL] = ActionType.RUN_SHELL
    command: str = Field(..., min_length=1)
    reason: str = ""


class CallMCPAction(BaseModel):
    """Call an external Model Context Protocol (MCP) tool directly."""

    type: Literal[ActionType.CALL_MCP] = ActionType.CALL_MCP
    server: str = Field(..., min_length=1, description="Configured MCP server name")
    tool: str = Field(..., min_length=1, description="Tool name exposed by the MCP server")
    arguments: dict[str, Any] = Field(default_factory=dict)


class AskUserAction(BaseModel):
    type: Literal[ActionType.ASK_USER] = ActionType.ASK_USER
    question: str


class DoneAction(BaseModel):
    type: Literal[ActionType.DONE] = ActionType.DONE
    summary: str = "Task completed."


PilotAction = Union[
    ClickAction,
    DoubleClickAction,
    RightClickAction,
    MoveAction,
    DragAction,
    TypeAction,
    PressKeyAction,
    HotkeyAction,
    ScrollAction,
    WaitAction,
    AnnotateAction,
    ClearAnnotationsAction,
    RunShellAction,
    CallMCPAction,
    AskUserAction,
    DoneAction,
]


class AgentPlan(BaseModel):
    """Structured turn output returned by any AI provider."""

    thought: str = Field(default="", description="Brief reasoning about what is on screen")
    spoken_reply: str = Field(
        default="",
        description="Optional short natural-language update shown on HUD / spoken to the user",
    )
    actions: list[PilotAction] = Field(default_factory=list)


def parse_action(raw: dict[str, Any]) -> PilotAction:
    """Parse a raw JSON dictionary into a validated PilotAction."""
    action_type = str(raw.get("type", "")).lower().strip()
    model_map: dict[str, type[BaseModel]] = {
        ActionType.CLICK.value: ClickAction,
        ActionType.DOUBLE_CLICK.value: DoubleClickAction,
        ActionType.RIGHT_CLICK.value: RightClickAction,
        ActionType.MOVE.value: MoveAction,
        ActionType.DRAG.value: DragAction,
        ActionType.TYPE.value: TypeAction,
        ActionType.PRESS_KEY.value: PressKeyAction,
        ActionType.HOTKEY.value: HotkeyAction,
        ActionType.SCROLL.value: ScrollAction,
        ActionType.WAIT.value: WaitAction,
        ActionType.ANNOTATE.value: AnnotateAction,
        ActionType.CLEAR_ANNOTATIONS.value: ClearAnnotationsAction,
        ActionType.RUN_SHELL.value: RunShellAction,
        ActionType.CALL_MCP.value: CallMCPAction,
        ActionType.ASK_USER.value: AskUserAction,
        ActionType.DONE.value: DoneAction,
    }
    cls = model_map.get(action_type)
    if cls is None:
        raise ValueError(f"Unsupported action type: {action_type!r}")
    return cls.model_validate(raw)  # type: ignore[return-value]


def actions_json_schema() -> dict[str, Any]:
    """Return a clean JSON schema describing AgentPlan for structured outputs."""
    return AgentPlan.model_json_schema()
