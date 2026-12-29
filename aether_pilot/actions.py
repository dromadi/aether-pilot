"""Typed action schema for Aether Pilot v2.0 computer-use, accessibility, & browser engine.

Supports three complementary precision layers:
1. Native UI Accessibility Actions (`click_element`, `type_element` by `element_id`)
2. Direct Browser CDP DOM Actions (`browser_navigate`, `browser_click`, `browser_type`, `browser_read`)
3. Normalized `0..1000` Vision Screen Actions (`click`, `drag`, `type`, `hotkey`, `annotate`, etc.)
"""

from __future__ import annotations

import sys
from enum import Enum
from typing import Any, Literal, Optional, Union

from pydantic import BaseModel, Field, field_validator


class ActionType(str, Enum):
    CLICK = "click"
    DOUBLE_CLICK = "double_click"
    RIGHT_CLICK = "right_click"
    LONG_PRESS = "long_press"
    CLICK_ELEMENT = "click_element"
    TYPE_ELEMENT = "type_element"
    MOVE = "move"
    DRAG = "drag"
    TYPE = "type"
    CLIPBOARD = "clipboard"
    PRESS_KEY = "press_key"
    HOTKEY = "hotkey"
    SCROLL = "scroll"
    WAIT = "wait"
    ANNOTATE = "annotate"
    CLEAR_ANNOTATIONS = "clear_annotations"
    BROWSER_NAVIGATE = "browser_navigate"
    BROWSER_CLICK = "browser_click"
    BROWSER_TYPE = "browser_type"
    BROWSER_READ = "browser_read"
    RUN_SHELL = "run_shell"
    CALL_MCP = "call_mcp"
    ASK_USER = "ask_user"
    DONE = "done"


# Other names models use for keys, mapped to one canonical name
_KEY_ALIASES = {
    "control": "ctrl",
    "windows": "win",
    "del": "delete",
    "return": "enter",
    "arrowup": "up",
    "arrowdown": "down",
    "arrowleft": "left",
    "arrowright": "right",
    "page_up": "pageup",
    "page_down": "pagedown",
    "spacebar": "space",
    "escape": "esc",
    "opt": "option",
    # The characters themselves
    "\n": "enter",
    "\r": "enter",
    "\t": "tab",
    " ": "space",
    # One side of the keyboard; "ctrlleft" and "ctrl" are the same key to the safety rules
    **{f"{name}{side}": name for name in ("ctrl", "shift", "alt", "win", "option") for side in ("left", "right")},
}


_DESKTOP_KEY_ALIASES = {
    "volume_up": "volumeup",
    "volume_down": "volumedown",
    "volume_mute": "volumemute",
    "mute": "volumemute",
    "play_pause": "playpause",
}


def canonical_key(key: str) -> str:
    name = key.lower()
    name = name if name in _KEY_ALIASES else name.strip()
    return _KEY_ALIASES.get(name, name)


def normalize_key_for_platform(key: str) -> str:
    """The key that is really pressed on this system: "cmd" is Ctrl on Windows and Linux."""
    k = canonical_key(key)
    k = _DESKTOP_KEY_ALIASES.get(k, k)
    if sys.platform == "darwin":
        if k in ("cmd", "super", "meta", "win"):
            return "command"
        if k == "alt":
            return "option"
    else:
        if k in ("cmd", "command"):
            return "ctrl"
        if k in ("super", "meta"):
            return "win"
        if k == "option":
            return "alt"
    return k


MODIFIERS = frozenset({"ctrl", "shift", "command", "win", "option", "alt"})


def modifiers_first(keys: list[str]) -> list[str]:
    """The order to press them in: with ["c", "ctrl"] as written, "c" would be typed."""
    return sorted(keys, key=lambda key: normalize_key_for_platform(key) not in MODIFIERS)


def _split_combo(key: str) -> list[str]:
    """Split "ctrl+shift+t" into its keys; a lone "+" is the plus key itself."""
    parts = [part for part in key.split("+") if part.strip()]
    if key.strip().endswith("+"):
        parts.append("+")
    return parts


def _clamp_norm(value: int | float) -> int:
    try:
        return max(0, min(1000, round(float(value))))
    except (TypeError, OverflowError) as exc:  # a list or infinity; callers expect ValueError
        raise ValueError(f"{value!r} is not a coordinate from 0 to 1000") from exc


class ClickAction(BaseModel):
    type: Literal[ActionType.CLICK] = ActionType.CLICK
    x: int = Field(..., description="Normalized X coordinate (0..1000)")
    y: int = Field(..., description="Normalized Y coordinate (0..1000)")
    label: str = Field(default="", description="Short description of the UI target")

    @field_validator("x", "y", mode="before")
    @classmethod
    def clamp(cls, v: int | float) -> int:
        return _clamp_norm(v)


class DoubleClickAction(BaseModel):
    type: Literal[ActionType.DOUBLE_CLICK] = ActionType.DOUBLE_CLICK
    x: int
    y: int
    label: str = ""

    @field_validator("x", "y", mode="before")
    @classmethod
    def clamp(cls, v: int | float) -> int:
        return _clamp_norm(v)


class RightClickAction(BaseModel):
    type: Literal[ActionType.RIGHT_CLICK] = ActionType.RIGHT_CLICK
    x: int
    y: int
    label: str = ""

    @field_validator("x", "y", mode="before")
    @classmethod
    def clamp(cls, v: int | float) -> int:
        return _clamp_norm(v)


class LongPressAction(BaseModel):
    """Press and hold at (x, y) — useful for Android context menus & desktop hold targets."""

    type: Literal[ActionType.LONG_PRESS] = ActionType.LONG_PRESS
    x: int
    y: int
    duration: float = Field(default=0.8, ge=0.2, le=5.0)
    label: str = ""

    @field_validator("x", "y", mode="before")
    @classmethod
    def clamp(cls, v: int | float) -> int:
        return _clamp_norm(v)


class ClickElementAction(BaseModel):
    """Click an indexed Native OS / Android Accessibility UI element by `element_id`."""

    type: Literal[ActionType.CLICK_ELEMENT] = ActionType.CLICK_ELEMENT
    element_id: int = Field(..., ge=1, description="Element ID (#N) from NATIVE UI ACCESSIBILITY TREE")
    button: Literal["left", "right", "double"] = "left"
    label: str = ""


class TypeElementAction(BaseModel):
    """Focus and type into an indexed Native OS / Android Accessibility UI element."""

    type: Literal[ActionType.TYPE_ELEMENT] = ActionType.TYPE_ELEMENT
    element_id: int = Field(..., ge=1, description="Element ID (#N) from NATIVE UI ACCESSIBILITY TREE")
    text: str
    press_enter: bool = False
    clear_before: bool = False
    label: str = ""


class MoveAction(BaseModel):
    type: Literal[ActionType.MOVE] = ActionType.MOVE
    x: int
    y: int

    @field_validator("x", "y", mode="before")
    @classmethod
    def clamp(cls, v: int | float) -> int:
        return _clamp_norm(v)


class DragAction(BaseModel):
    type: Literal[ActionType.DRAG] = ActionType.DRAG
    start_x: int
    start_y: int
    end_x: int
    end_y: int
    label: str = ""

    @field_validator("start_x", "start_y", "end_x", "end_y", mode="before")
    @classmethod
    def clamp(cls, v: int | float) -> int:
        return _clamp_norm(v)


class TypeAction(BaseModel):
    type: Literal[ActionType.TYPE] = ActionType.TYPE
    text: str = Field(..., description="Text to type at the current cursor focus")
    press_enter: bool = Field(default=False, description="Press Enter after typing")
    clear_before: bool = Field(default=False, description="Select-all & delete before typing")


class ClipboardAction(BaseModel):
    """Copy text to the OS clipboard or paste immediately (handles Unicode/multi-line)."""

    type: Literal[ActionType.CLIPBOARD] = ActionType.CLIPBOARD
    operation: Literal["copy", "paste"] = "paste"
    text: str = Field(default="", description="Text to place on clipboard before pasting")


class PressKeyAction(BaseModel):
    type: Literal[ActionType.PRESS_KEY] = ActionType.PRESS_KEY
    key: str = Field(..., min_length=1, description="Single key name (e.g., enter, tab, escape)")


class HotkeyAction(BaseModel):
    type: Literal[ActionType.HOTKEY] = ActionType.HOTKEY
    keys: list[str] = Field(..., min_length=1, description="Key combination, e.g. ['ctrl', 'c']")

    @field_validator("keys")
    @classmethod
    def split_combos(cls, v: list[str]) -> list[str]:
        return [part for key in v for part in _split_combo(key)] or v


class ScrollAction(BaseModel):
    type: Literal[ActionType.SCROLL] = ActionType.SCROLL
    direction: Literal["up", "down", "left", "right"] = "down"
    amount: int = Field(default=400, ge=10, le=3000)
    x: Optional[int] = None
    y: Optional[int] = None

    @field_validator("x", "y", mode="before")
    @classmethod
    def clamp_opt(cls, v: Optional[int | float]) -> Optional[int]:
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

    @field_validator("x", "y", "width", "height", mode="before")
    @classmethod
    def clamp(cls, v: int | float) -> int:
        return _clamp_norm(v)


class ClearAnnotationsAction(BaseModel):
    type: Literal[ActionType.CLEAR_ANNOTATIONS] = ActionType.CLEAR_ANNOTATIONS


class BrowserNavigateAction(BaseModel):
    """Navigate an active (or auto-launched) CDP browser directly to an HTTP(S) URL."""

    type: Literal[ActionType.BROWSER_NAVIGATE] = ActionType.BROWSER_NAVIGATE
    url: str = Field(..., min_length=1)
    launch_if_needed: bool = True


class BrowserClickAction(BaseModel):
    """Click a live DOM element via Chrome DevTools Protocol without hijacking the mouse."""

    type: Literal[ActionType.BROWSER_CLICK] = ActionType.BROWSER_CLICK
    dom_id: Optional[int] = Field(default=None, ge=1)
    selector: str = ""
    label: str = ""


class BrowserTypeAction(BaseModel):
    """Type into a live DOM input/textarea via Chrome DevTools Protocol (React/Vue-safe)."""

    type: Literal[ActionType.BROWSER_TYPE] = ActionType.BROWSER_TYPE
    dom_id: Optional[int] = Field(default=None, ge=1)
    selector: str = ""
    text: str
    press_enter: bool = False
    clear_before: bool = True
    label: str = ""


class BrowserReadAction(BaseModel):
    """Extract clean visible text from the active browser tab via CDP."""

    type: Literal[ActionType.BROWSER_READ] = ActionType.BROWSER_READ
    max_chars: int = Field(default=1500, ge=200, le=6000)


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
    LongPressAction,
    ClickElementAction,
    TypeElementAction,
    MoveAction,
    DragAction,
    TypeAction,
    ClipboardAction,
    PressKeyAction,
    HotkeyAction,
    ScrollAction,
    WaitAction,
    AnnotateAction,
    ClearAnnotationsAction,
    BrowserNavigateAction,
    BrowserClickAction,
    BrowserTypeAction,
    BrowserReadAction,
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
    if action_type == ActionType.PRESS_KEY.value and len(_split_combo(str(raw.get("key", "")))) > 1:
        return HotkeyAction(keys=[str(raw["key"])])  # "ctrl+c" sent as a single key
    model_map: dict[str, type[BaseModel]] = {
        ActionType.CLICK.value: ClickAction,
        ActionType.DOUBLE_CLICK.value: DoubleClickAction,
        ActionType.RIGHT_CLICK.value: RightClickAction,
        ActionType.LONG_PRESS.value: LongPressAction,
        ActionType.CLICK_ELEMENT.value: ClickElementAction,
        ActionType.TYPE_ELEMENT.value: TypeElementAction,
        ActionType.MOVE.value: MoveAction,
        ActionType.DRAG.value: DragAction,
        ActionType.TYPE.value: TypeAction,
        ActionType.CLIPBOARD.value: ClipboardAction,
        ActionType.PRESS_KEY.value: PressKeyAction,
        ActionType.HOTKEY.value: HotkeyAction,
        ActionType.SCROLL.value: ScrollAction,
        ActionType.WAIT.value: WaitAction,
        ActionType.ANNOTATE.value: AnnotateAction,
        ActionType.CLEAR_ANNOTATIONS.value: ClearAnnotationsAction,
        ActionType.BROWSER_NAVIGATE.value: BrowserNavigateAction,
        ActionType.BROWSER_CLICK.value: BrowserClickAction,
        ActionType.BROWSER_TYPE.value: BrowserTypeAction,
        ActionType.BROWSER_READ.value: BrowserReadAction,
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
