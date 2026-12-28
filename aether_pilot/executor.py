"""OS input executor for Aether Pilot.

Translates validated PilotActions into real mouse, keyboard, overlay, and shell
operations while respecting action speed profiles and user mouse takeover.
"""

from __future__ import annotations

import subprocess
import time
from dataclasses import dataclass
from typing import Callable, Optional, Protocol

from aether_pilot.actions import (
    AnnotateAction,
    AskUserAction,
    ClearAnnotationsAction,
    ClickAction,
    DoneAction,
    DoubleClickAction,
    DragAction,
    HotkeyAction,
    MoveAction,
    PilotAction,
    PressKeyAction,
    RightClickAction,
    RunShellAction,
    ScrollAction,
    TypeAction,
    WaitAction,
)
from aether_pilot.config import AetherConfig
from aether_pilot.safety import MouseTakeoverDetector
from aether_pilot.screen import MonitorBounds


class UserTakeoverError(RuntimeError):
    """Raised when the human user moves the mouse to take over control."""


class InputBackend(Protocol):
    """Abstract OS input backend (allows clean mocking in headless tests)."""

    def position(self) -> tuple[int, int]: ...
    def move_to(self, x: int, y: int, duration: float) -> None: ...
    def click(self, x: int, y: int, clicks: int = 1, button: str = "left", duration: float = 0.0) -> None: ...
    def drag(self, sx: int, sy: int, ex: int, ey: int, duration: float) -> None: ...
    def write(self, text: str, interval: float) -> None: ...
    def press(self, key: str) -> None: ...
    def hotkey(self, keys: list[str]) -> None: ...
    def scroll(self, direction: str, amount: int, x: Optional[int], y: Optional[int]) -> None: ...


class PyAutoGUIBackend:
    """Real cross-platform OS input backend via pyautogui."""

    def __init__(self) -> None:
        import pyautogui

        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.02
        self._pg = pyautogui

    def position(self) -> tuple[int, int]:
        pt = self._pg.position()
        return int(pt.x), int(pt.y)

    def move_to(self, x: int, y: int, duration: float) -> None:
        self._pg.moveTo(x, y, duration=duration, tween=self._pg.easeOutQuad)

    def click(
        self,
        x: int,
        y: int,
        clicks: int = 1,
        button: str = "left",
        duration: float = 0.0,
    ) -> None:
        self._pg.moveTo(x, y, duration=duration, tween=self._pg.easeOutQuad)
        self._pg.click(x=x, y=y, clicks=clicks, button=button)

    def drag(self, sx: int, sy: int, ex: int, ey: int, duration: float) -> None:
        self._pg.moveTo(sx, sy, duration=min(0.15, duration))
        self._pg.dragTo(ex, ey, duration=max(0.15, duration), button="left")

    def write(self, text: str, interval: float) -> None:
        self._pg.write(text, interval=interval)

    def press(self, key: str) -> None:
        self._pg.press(key)

    def hotkey(self, keys: list[str]) -> None:
        self._pg.hotkey(*keys)

    def scroll(self, direction: str, amount: int, x: Optional[int], y: Optional[int]) -> None:
        if x is not None and y is not None:
            self._pg.moveTo(x, y, duration=0.08)
        if direction == "up":
            self._pg.scroll(abs(amount))
        elif direction == "down":
            self._pg.scroll(-abs(amount))
        elif direction == "left":
            self._pg.hscroll(-abs(amount))
        elif direction == "right":
            self._pg.hscroll(abs(amount))


@dataclass
class ExecutionOutcome:
    ok: bool
    message: str
    shell_output: str = ""
    finished: bool = False
    needs_user_input: bool = False


class ActionExecutor:
    """Executes PilotActions on the desktop with overlay hooks and takeover checks."""

    def __init__(
        self,
        config: AetherConfig,
        backend: Optional[InputBackend] = None,
        on_click_visual: Optional[Callable[[int, int, str], None]] = None,
        on_annotate: Optional[Callable[[AnnotateAction, MonitorBounds], None]] = None,
        on_clear_annotations: Optional[Callable[[], None]] = None,
    ) -> None:
        self.config = config
        self._backend = backend
        self.takeover = MouseTakeoverDetector(threshold_px=config.mouse_takeover_threshold_px)
        self.on_click_visual = on_click_visual
        self.on_annotate = on_annotate
        self.on_clear_annotations = on_clear_annotations

    @property
    def backend(self) -> InputBackend:
        if self._backend is None:
            self._backend = PyAutoGUIBackend()
        return self._backend

    def reset_takeover(self) -> None:
        self.takeover.reset()

    def _check_takeover(self) -> None:
        if not self.config.pause_on_mouse_takeover:
            return
        cx, cy = self.backend.position()
        if self.takeover.check_takeover(cx, cy):
            raise UserTakeoverError(
                f"User moved mouse to ({cx}, {cy}); pausing Aether Pilot."
            )

    def execute(self, action: PilotAction, monitor: MonitorBounds) -> ExecutionOutcome:
        """Execute a single validated PilotAction."""
        speed = self.config.speed_profile()
        move_dur = speed["move_duration"]
        type_int = speed["type_interval"]

        # Check whether the user grabbed the mouse before performing input actions
        if isinstance(
            action,
            (
                ClickAction,
                DoubleClickAction,
                RightClickAction,
                MoveAction,
                DragAction,
                TypeAction,
                PressKeyAction,
                HotkeyAction,
                ScrollAction,
            ),
        ):
            self._check_takeover()

        if isinstance(action, ClickAction):
            px, py = monitor.norm_to_pixel(action.x, action.y)
            if self.on_click_visual:
                self.on_click_visual(px, py, action.label)
            self.backend.click(px, py, clicks=1, button="left", duration=move_dur)
            self.takeover.record_agent_position(px, py)
            return ExecutionOutcome(True, f"Clicked ({action.x}, {action.y}) {action.label}".strip())

        if isinstance(action, DoubleClickAction):
            px, py = monitor.norm_to_pixel(action.x, action.y)
            if self.on_click_visual:
                self.on_click_visual(px, py, action.label)
            self.backend.click(px, py, clicks=2, button="left", duration=move_dur)
            self.takeover.record_agent_position(px, py)
            return ExecutionOutcome(True, f"Double-clicked ({action.x}, {action.y}) {action.label}".strip())

        if isinstance(action, RightClickAction):
            px, py = monitor.norm_to_pixel(action.x, action.y)
            if self.on_click_visual:
                self.on_click_visual(px, py, action.label)
            self.backend.click(px, py, clicks=1, button="right", duration=move_dur)
            self.takeover.record_agent_position(px, py)
            return ExecutionOutcome(True, f"Right-clicked ({action.x}, {action.y}) {action.label}".strip())

        if isinstance(action, MoveAction):
            px, py = monitor.norm_to_pixel(action.x, action.y)
            self.backend.move_to(px, py, duration=move_dur)
            self.takeover.record_agent_position(px, py)
            return ExecutionOutcome(True, f"Moved cursor to ({action.x}, {action.y})")

        if isinstance(action, DragAction):
            sx, sy = monitor.norm_to_pixel(action.start_x, action.start_y)
            ex, ey = monitor.norm_to_pixel(action.end_x, action.end_y)
            self.backend.drag(sx, sy, ex, ey, duration=max(0.2, move_dur))
            self.takeover.record_agent_position(ex, ey)
            return ExecutionOutcome(True, f"Dragged from ({action.start_x},{action.start_y}) to ({action.end_x},{action.end_y})")

        if isinstance(action, TypeAction):
            self.backend.write(action.text, interval=type_int)
            if action.press_enter:
                self.backend.press("enter")
            return ExecutionOutcome(True, f"Typed {len(action.text)} chars")

        if isinstance(action, PressKeyAction):
            self.backend.press(action.key)
            return ExecutionOutcome(True, f"Pressed key '{action.key}'")

        if isinstance(action, HotkeyAction):
            self.backend.hotkey(action.keys)
            return ExecutionOutcome(True, f"Pressed hotkey {'+'.join(action.keys)}")

        if isinstance(action, ScrollAction):
            px = py = None
            if action.x is not None and action.y is not None:
                px, py = monitor.norm_to_pixel(action.x, action.y)
            self.backend.scroll(action.direction, action.amount, px, py)
            if px is not None and py is not None:
                self.takeover.record_agent_position(px, py)
            return ExecutionOutcome(True, f"Scrolled {action.direction} by {action.amount}")

        if isinstance(action, WaitAction):
            time.sleep(action.seconds)
            return ExecutionOutcome(True, f"Waited {action.seconds:.1f}s")

        if isinstance(action, AnnotateAction):
            if self.on_annotate:
                self.on_annotate(action, monitor)
            return ExecutionOutcome(True, f"Drew {action.kind} annotation: {action.text}")

        if isinstance(action, ClearAnnotationsAction):
            if self.on_clear_annotations:
                self.on_clear_annotations()
            return ExecutionOutcome(True, "Cleared on-screen annotations")

        if isinstance(action, RunShellAction):
            proc = subprocess.run(
                action.command,
                shell=True,
                capture_output=True,
                text=True,
                timeout=30,
            )
            combined = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            combined = combined.strip()[:2000]
            return ExecutionOutcome(
                ok=proc.returncode == 0,
                message=f"Shell exited with code {proc.returncode}",
                shell_output=combined,
            )

        if isinstance(action, AskUserAction):
            return ExecutionOutcome(
                ok=True,
                message=action.question,
                needs_user_input=True,
            )

        if isinstance(action, DoneAction):
            return ExecutionOutcome(
                ok=True,
                message=action.summary,
                finished=True,
            )

        return ExecutionOutcome(False, f"Unknown action: {action!r}")
