"""What the agent has typed into each window and not submitted yet.

A question about Enter must show the line that would run, also when it was typed in pieces.
"""

from __future__ import annotations

import re
from collections.abc import Hashable
from dataclasses import dataclass, field
from typing import Optional

from aether_pilot.actions import (
    BrowserTypeAction,
    ClickAction,
    ClickElementAction,
    ClipboardAction,
    DoubleClickAction,
    DragAction,
    HotkeyAction,
    LongPressAction,
    PilotAction,
    PressKeyAction,
    RightClickAction,
    TypeAction,
    TypeElementAction,
    normalize_key_for_platform,
)
from aether_pilot.focus import WindowKind

_POINTER = (
    ClickAction, DoubleClickAction, RightClickAction, LongPressAction, ClickElementAction, DragAction,
)  # fmt: skip
_MODIFIERS = {"ctrl", "shift", "command", "win", "option", "alt"}
# Line breaks submit a line. In a terminal some other control characters do too.
_SUBMITTING_TEXT = re.compile(r"[\x00-\x08\x0a-\x1f\x7f\x85\u2028\u2029]")
# Open a box where Enter starts a program by name. On macOS it does not become the active app.
_LAUNCHER_SHORTCUTS = {
    frozenset({"win"}), frozenset({"win", "r"}), frozenset({"win", "s"}), frozenset({"win", "q"}),
    frozenset({"ctrl", "esc"}), frozenset({"alt", "f2"}), frozenset({"command", "space"}),
}  # fmt: skip
_PASTE_KEYS = {
    frozenset({"ctrl", "v"}), frozenset({"command", "v"}), frozenset({"ctrl", "shift", "v"}),
    frozenset({"shift", "insert"}),
}  # fmt: skip
_COPY_KEYS = {
    frozenset({"ctrl", "c"}), frozenset({"command", "c"}), frozenset({"ctrl", "x"}),
    frozenset({"command", "x"}), frozenset({"ctrl", "shift", "c"}), frozenset({"ctrl", "insert"}),
    frozenset({"shift", "delete"}), frozenset({"printscreen"}),
}  # fmt: skip


# Android also takes key codes
_ANDROID_KEYS = {
    "66": "enter", "160": "enter", "keycode_enter": "enter", "keycode_numpad_enter": "enter",
    "62": "space", "keycode_space": "space",
}  # fmt: skip


def pressed_keys(action: PilotAction) -> frozenset[str]:
    """The keys of a key press or shortcut, by the names they really have on this system."""
    if isinstance(action, PressKeyAction):
        key = normalize_key_for_platform(action.key)
        return frozenset({_ANDROID_KEYS.get(key, key)})
    if isinstance(action, HotkeyAction):
        return frozenset(normalize_key_for_platform(k) for k in action.keys)
    return frozenset()


def pastes(action: PilotAction) -> bool:
    return pressed_keys(action) in _PASTE_KEYS or (
        isinstance(action, ClipboardAction) and action.operation == "paste"
    )


def enters_text(action: PilotAction) -> bool:
    """Whether the action types into the window that has the keyboard."""
    return isinstance(action, TypeAction) or pastes(action)


def moves_keyboard(action: PilotAction) -> bool:
    """Whether another window may have the keyboard afterwards."""
    return isinstance(action, (*_POINTER, TypeElementAction))


def is_pasted(text: str) -> bool:
    """Whether typing this on the desktop goes through the clipboard."""
    return not text.isascii() or "\n" in text


def submits(text: str) -> bool:
    return bool(_SUBMITTING_TEXT.search(text))


@dataclass
class Line:
    text: str = ""
    unsure: bool = False  # there may be more, from a paste or the history for example
    kind: WindowKind = WindowKind.UNKNOWN
    fields: list[str] = field(default_factory=list)  # typed before a Tab or a click, maybe on the same line

    @property
    def parts(self) -> tuple[str, ...]:
        return (*self.fields, self.text)


class TypedLines:
    """Follows the agent's own keys. What the user types meanwhile is not known here."""

    _MAX_LENGTH = 4000
    _MAX_FIELDS = 50

    def __init__(self) -> None:
        self.clipboard = ""  # what the agent itself put there; "" when it may be something else
        self.launcher_open = False
        self._lines: dict[Hashable, Line] = {}

    def new_task(self) -> None:
        """The user may have used the computer meanwhile."""
        self.launcher_open = False
        for line in self._lines.values():
            line.unsure = True

    def _key(self, window: Hashable, kind: WindowKind) -> Hashable:
        return "launcher" if self.launcher_open and kind == WindowKind.LAUNCHER else window

    def in_window(self, window: Hashable, kind: WindowKind) -> Line:
        return self._lines.get(self._key(window, kind)) or Line()

    def doubt(self, action: Optional[PilotAction], window: Hashable, kind: WindowKind) -> None:
        """`action` failed halfway, so part of its text may have gone in."""
        line = self._lines.setdefault(self._key(window, kind), Line(kind=kind))
        if action is not None and (enters_text(action) or isinstance(action, TypeElementAction)):
            self._add(line, getattr(action, "text", ""))
        line.unsure = True

    def follow(self, action: PilotAction, window: Hashable, kind: WindowKind) -> None:
        """Note what `action` changed. `window` had the keyboard while it was carried out."""
        if isinstance(action, BrowserTypeAction):
            return  # goes to the page, not through the keyboard
        line = self._lines.setdefault(self._key(window, kind), Line(kind=kind))
        keys = pressed_keys(action)

        if getattr(action, "text", "") and (
            isinstance(action, ClipboardAction)
            or (isinstance(action, (TypeAction, TypeElementAction)) and is_pasted(action.text))
        ):
            self.clipboard = action.text
        elif keys in _COPY_KEYS:
            self.clipboard = ""

        if isinstance(action, TypeElementAction) or enters_text(action):
            if getattr(action, "clear_before", False):
                if kind == WindowKind.LAUNCHER:
                    line.text, line.unsure = "", False
                else:  # Ctrl+A does not select everything in every program
                    self._next_field(line)
            known = getattr(action, "text", "")
            self._add(line, known or self.clipboard)
            if not known:
                line.unsure = True  # the user may have copied something else since
            if getattr(action, "press_enter", False):
                self._submitted(line)
        elif keys in _LAUNCHER_SHORTCUTS:
            self._lines = {w: ln for w, ln in self._lines.items() if ln.kind != WindowKind.LAUNCHER}
            self.launcher_open = True
        elif "enter" in keys or keys == {"ctrl", "c"}:
            self._submitted(line)
            line.unsure = bool(keys - _MODIFIERS - {"enter", "c"})  # typed after it, maybe
        elif keys == {"backspace"}:
            line.unsure = line.unsure or not line.text
            line.text = line.text[:-1]
        elif keys == {"tab"} or isinstance(action, _POINTER):
            if isinstance(action, _POINTER):
                self.launcher_open = False
            if kind == WindowKind.OTHER:
                self._next_field(line)
            line.unsure = True
        elif keys and not keys & (_MODIFIERS - {"shift"}):
            letters = [" " if k == "space" else k for k in sorted(keys) if len(k) == 1 or k == "space"]
            self._add(line, "".join(letters))
            line.unsure = line.unsure or len(keys) > 1 or not letters
            if keys == {"esc"}:
                self.launcher_open = False
        elif keys:
            line.unsure = True

    def _add(self, line: Line, text: str) -> None:
        *submitted, rest = _SUBMITTING_TEXT.split(line.text + text)
        if submitted:
            self._submitted(line)
        line.text = rest[-self._MAX_LENGTH :]
        line.unsure = line.unsure or "\t" in rest  # completes a name in a terminal

    def _next_field(self, line: Line) -> None:
        if line.text:
            line.fields = [*line.fields[-self._MAX_FIELDS :], line.text]
        line.text, line.unsure = "", True

    def _submitted(self, line: Line) -> None:
        line.text, line.unsure, line.fields = "", False, []
        self.launcher_open = False
