"""OS input executor for Aether Pilot.

Translates validated PilotActions into real mouse, keyboard, clipboard, overlay,
and sanitized shell operations while respecting action speed profiles, Unicode
clipboard fallback, macOS/Windows modifier normalization, and user mouse takeover.
"""

from __future__ import annotations

import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from aether_pilot.actions import (
    AnnotateAction,
    AskUserAction,
    ClearAnnotationsAction,
    ClickAction,
    ClipboardAction,
    DoneAction,
    DoubleClickAction,
    DragAction,
    HotkeyAction,
    LongPressAction,
    MoveAction,
    PilotAction,
    PressKeyAction,
    RightClickAction,
    RunShellAction,
    ScrollAction,
    TypeAction,
    WaitAction,
    canonical_key,
    modifiers_first,
    normalize_key_for_platform,
)
from aether_pilot.android import AndroidADBError, AndroidInputBackend
from aether_pilot.config import AetherConfig
from aether_pilot.focus import FocusedWindow, read_focused_window, read_window_at
from aether_pilot.platform_utils import import_pyautogui, windows_no_window_kwargs
from aether_pilot.safety import MouseTakeoverDetector
from aether_pilot.screen import MonitorBounds
from aether_pilot.typed_lines import is_pasted, submits


class UserTakeoverError(RuntimeError):
    """Raised when the human user moves the mouse to take over control."""


# Sensitive env vars stripped from child `RunShellAction` processes
_SENSITIVE_ENV_KEYS = {
    "GEMINI_API_KEY",
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "OPENROUTER_API_KEY",
}


_NOTICE_WITHIN = 0.15  # seconds until Stop takes effect inside a long action


def _end_with_children(proc: subprocess.Popen[str]) -> None:
    """End a shell and everything it started; ending only the shell leaves the command running."""
    try:
        if os.name == "nt":
            system = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")
            subprocess.run(
                [os.path.join(system, "taskkill.exe"), "/T", "/F", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
                **windows_no_window_kwargs(),
            )
        else:
            os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, subprocess.SubprocessError):
        proc.kill()
    try:
        proc.communicate(timeout=2)
    except subprocess.TimeoutExpired:
        pass  # something that left the group still holds the output


def primary_modifier_key() -> str:
    return "command" if sys.platform == "darwin" else "ctrl"


def copy_text_to_clipboard(text: str) -> bool:
    """Copy Unicode text to the OS clipboard using native OS tools or Qt."""
    if os.name == "nt":
        try:
            import pyperclip  # Win32 clipboard API; safe from any thread

            pyperclip.copy(text)
            return True
        except Exception:
            pass

    # QClipboard only works on the GUI thread; the agent executes actions on workers,
    # where setText() fails silently and the old clipboard would be pasted instead.
    if threading.current_thread() is threading.main_thread():
        try:
            from PySide6.QtGui import QGuiApplication

            if QGuiApplication.instance() is not None:
                QGuiApplication.clipboard().setText(text)
                return True
        except Exception:
            pass

    cmds: list[list[str]] = []
    if sys.platform == "darwin":
        cmds.append(["pbcopy"])
    elif os.name == "nt":
        cmds.append(["clip"])
    else:
        cmds.extend(
            [
                ["wl-copy"],
                ["xclip", "-selection", "clipboard"],
                ["xsel", "--clipboard", "--input"],
            ]
        )

    # clip.exe reads UTF-16; every other tool reads UTF-8
    payload = text.encode("utf-16" if os.name == "nt" else "utf-8")
    for cmd in cmds:
        try:
            # DEVNULL, not pipes: wl-copy/xclip keep a daemon that would hold a pipe open
            proc = subprocess.run(
                cmd,
                input=payload,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
                check=False,
                **windows_no_window_kwargs(),
            )
            if proc.returncode == 0:
                return True
        except (FileNotFoundError, subprocess.SubprocessError):
            continue
    return False


def scroll_units(amount: int) -> int:
    """Convert a pixel-like scroll amount to pyautogui's per-OS wheel units."""
    size = abs(int(amount))
    if sys.platform == "win32":
        return size  # raw wheel delta (120 per notch)
    if sys.platform == "darwin":
        return max(1, round(size / 20))  # lines
    return max(1, round(size / 100))  # whole wheel clicks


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
    """Real cross-platform OS input backend via pyautogui with Unicode paste fallback."""

    def __init__(self) -> None:
        pyautogui = import_pyautogui()
        pyautogui.FAILSAFE = True
        pyautogui.PAUSE = 0.02
        self._pg = pyautogui

    def position(self) -> tuple[int, int]:
        pt = self._pg.position()
        return int(pt.x), int(pt.y)

    def _off_corner(self, x: int, y: int) -> tuple[int, int]:
        """Keep out of the exact screen corners, where pyautogui aborts as if the user
        had thrown the mouse there."""
        width, height = self._pg.size()
        if x in (0, width - 1, width) and y in (0, height - 1, height):
            return (2 if x == 0 else width - 3), (2 if y == 0 else height - 3)
        return x, y

    def _key(self, key: str) -> str:
        name = normalize_key_for_platform(key)
        if not self._pg.isValidKey(name):
            raise ValueError(f"Unknown key {key!r}")  # pyautogui would silently do nothing
        return name

    def move_to(self, x: int, y: int, duration: float) -> None:
        x, y = self._off_corner(x, y)
        self._pg.moveTo(x, y, duration=duration, tween=self._pg.easeOutQuad)

    def click(
        self,
        x: int,
        y: int,
        clicks: int = 1,
        button: str = "left",
        duration: float = 0.0,
    ) -> None:
        x, y = self._off_corner(x, y)
        self._pg.moveTo(x, y, duration=duration, tween=self._pg.easeOutQuad)
        self._pg.click(x=x, y=y, clicks=clicks, button=button)

    def long_press(self, x: int, y: int, duration: float = 0.8) -> None:
        x, y = self._off_corner(x, y)
        self._pg.moveTo(x, y, duration=0.12, tween=self._pg.easeOutQuad)
        self._pg.mouseDown(x=x, y=y, button="left")
        try:
            time.sleep(max(0.2, duration))
        finally:
            self._pg.mouseUp(x=x, y=y, button="left")

    def drag(self, sx: int, sy: int, ex: int, ey: int, duration: float) -> None:
        sx, sy = self._off_corner(sx, sy)
        ex, ey = self._off_corner(ex, ey)
        self._pg.moveTo(sx, sy, duration=min(0.15, duration))
        self._pg.dragTo(ex, ey, duration=max(0.15, duration), button="left")

    def write(self, text: str, interval: float) -> None:
        if not text:
            return
        # pyautogui.write drops non-ASCII characters; paste via clipboard when non-ASCII
        if is_pasted(text):
            if copy_text_to_clipboard(text):
                time.sleep(0.04)
                self._pg.hotkey(primary_modifier_key(), "v")
                return
        self._pg.write(text, interval=interval)

    def set_clipboard(self, text: str) -> bool:
        return copy_text_to_clipboard(text)

    def focused_window(self) -> FocusedWindow:
        return read_focused_window()

    def window_at(self, x: int, y: int) -> FocusedWindow:
        return read_window_at(x, y)

    def press(self, key: str) -> None:
        self._pg.press(self._key(key))

    def hotkey(self, keys: list[str]) -> None:
        norm_keys = [self._key(k) for k in keys]
        self._pg.hotkey(*norm_keys)

    def scroll(self, direction: str, amount: int, x: Optional[int], y: Optional[int]) -> None:
        if x is not None and y is not None:
            x, y = self._off_corner(x, y)
            self._pg.moveTo(x, y, duration=0.08)
        units = scroll_units(amount)
        if direction == "up":
            self._pg.scroll(units)
        elif direction == "down":
            self._pg.scroll(-units)
        elif direction in ("left", "right"):
            signed = units if direction == "right" else -units
            if sys.platform == "win32":
                # pyautogui.hscroll scrolls vertically on Windows; Shift+wheel is horizontal
                with self._pg.hold("shift"):
                    self._pg.scroll(-signed)
            else:
                self._pg.hscroll(signed)


@dataclass
class ExecutionOutcome:
    ok: bool
    message: str
    shell_output: str = ""
    finished: bool = False
    needs_user_input: bool = False


class ActionExecutor:
    """Executes PilotActions on desktop or Android with overlay hooks and takeover checks."""

    def __init__(
        self,
        config: AetherConfig,
        backend: Optional[InputBackend] = None,
        on_click_visual: Optional[Callable[[int, int, str], None]] = None,
        on_drag_visual: Optional[Callable[[int, int, int, int, str], None]] = None,
        on_annotate: Optional[Callable[[AnnotateAction, MonitorBounds], None]] = None,
        on_clear_annotations: Optional[Callable[[], None]] = None,
    ) -> None:
        self.config = config
        self._backend = backend
        self.takeover = MouseTakeoverDetector(threshold_px=config.mouse_takeover_threshold_px)
        self.on_click_visual = on_click_visual
        self.on_drag_visual = on_drag_visual
        self.on_annotate = on_annotate
        self.on_clear_annotations = on_clear_annotations
        self.last_escape_at = float("-inf")  # when the agent itself last pressed Esc
        # Asked just before text is submitted: another window may have opened while typing
        self.may_submit: Optional[Callable[[], bool]] = None
        self.interrupted: Callable[[], bool] = lambda: False  # the user pressed Stop, for example

    @property
    def backend(self) -> InputBackend:
        if self._backend is None:
            self._backend = PyAutoGUIBackend()
        return self._backend

    def set_backend(self, backend: Optional[InputBackend]) -> None:
        self._backend = backend
        self.reset_takeover()

    def focused_window(self) -> FocusedWindow:
        """Which desktop window has the keyboard, as far as this backend can tell."""
        read = getattr(self.backend, "focused_window", None)
        return read() if callable(read) else FocusedWindow()

    def window_at(self, x: int, y: int) -> FocusedWindow:
        read = getattr(self.backend, "window_at", None)
        return read(x, y) if callable(read) else FocusedWindow()

    def _submit_refused(self) -> Optional[ExecutionOutcome]:
        if self.may_submit is None or self.may_submit():
            return None
        return ExecutionOutcome(
            False, "Another window took the keyboard, so nothing was submitted. Look again."
        )

    def _write(self, text: str, interval: float) -> Optional[ExecutionOutcome]:
        """Type text; Stop and the user's hand on the mouse take effect while it goes in."""
        whole = isinstance(self.backend, AndroidInputBackend) or is_pasted(text)
        size = len(text) if whole else max(1, int(_NOTICE_WITHIN / max(interval, 0.002)))
        for start in range(0, len(text), size or 1):
            if start:
                self._check_takeover()
                if self.interrupted():
                    return ExecutionOutcome(False, f"Stopped after typing {start} of {len(text)} chars")
            self.backend.write(text[start : start + size], interval=interval)
        return None

    def _run_shell(self, command: str) -> ExecutionOutcome:
        # Strip sensitive API keys from child shell environment
        sanitized_env = {k: v for k, v in os.environ.items() if k not in _SENSITIVE_ENV_KEYS}
        options: dict[str, Any] = windows_no_window_kwargs()
        if os.name != "nt":
            options["start_new_session"] = True  # so that all of it can be ended
        proc = subprocess.Popen(
            command,
            shell=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            errors="replace",
            env=sanitized_env,
            **options,
        )
        deadline = time.monotonic() + 30
        while True:
            try:
                stdout, stderr = proc.communicate(timeout=_NOTICE_WITHIN)
                break
            except subprocess.TimeoutExpired:
                if self.interrupted():
                    why = "Shell command stopped by the user"
                elif time.monotonic() > deadline:
                    why = "Shell command timed out after 30s"
                else:
                    continue
                _end_with_children(proc)
                return ExecutionOutcome(ok=False, message=why, shell_output=f"Error: {why}.")
        combined = (stdout or "") + ("\n" + stderr if stderr else "")
        return ExecutionOutcome(
            ok=proc.returncode == 0,
            message=f"Shell exited with code {proc.returncode}",
            shell_output=combined.strip()[:2000],
        )

    def reset_takeover(self) -> None:
        self.takeover.reset()

    def _check_takeover(self) -> None:
        if not self.config.pause_on_mouse_takeover or isinstance(self.backend, AndroidInputBackend):
            return
        cx, cy = self.backend.position()
        if self.takeover.check_takeover(cx, cy):
            raise UserTakeoverError(
                f"User moved mouse to ({cx}, {cy}); pausing Aether Pilot."
            )

    def _sync_expected_cursor(self, fallback_x: int, fallback_y: int) -> None:
        try:
            ax, ay = self.backend.position()
            self.takeover.record_agent_position(ax, ay)
        except Exception:
            self.takeover.record_agent_position(fallback_x, fallback_y)

    def execute(self, action: PilotAction, monitor: MonitorBounds) -> ExecutionOutcome:
        """Execute a single validated PilotAction.

        An action that cannot be performed is reported back, so the model can try another way.
        """
        keys = [action.key] if isinstance(action, PressKeyAction) else getattr(action, "keys", [])
        presses_escape = any(canonical_key(k) == "esc" for k in keys)
        try:
            if presses_escape:
                self.last_escape_at = time.monotonic()
            return self._execute(action, monitor)
        except (AndroidADBError, ValueError, OSError, subprocess.SubprocessError) as exc:
            return ExecutionOutcome(False, f"{action.type.value} failed: {exc}")
        finally:
            if presses_escape:
                self.last_escape_at = time.monotonic()

    def _execute(self, action: PilotAction, monitor: MonitorBounds) -> ExecutionOutcome:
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
                LongPressAction,
                MoveAction,
                DragAction,
                TypeAction,
                ClipboardAction,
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
            self._sync_expected_cursor(px, py)
            return ExecutionOutcome(True, f"Clicked ({action.x}, {action.y}) {action.label}".strip())

        if isinstance(action, DoubleClickAction):
            px, py = monitor.norm_to_pixel(action.x, action.y)
            if self.on_click_visual:
                self.on_click_visual(px, py, action.label)
            self.backend.click(px, py, clicks=2, button="left", duration=move_dur)
            self._sync_expected_cursor(px, py)
            return ExecutionOutcome(True, f"Double-clicked ({action.x}, {action.y}) {action.label}".strip())

        if isinstance(action, RightClickAction):
            px, py = monitor.norm_to_pixel(action.x, action.y)
            if self.on_click_visual:
                self.on_click_visual(px, py, action.label)
            self.backend.click(px, py, clicks=1, button="right", duration=move_dur)
            self._sync_expected_cursor(px, py)
            return ExecutionOutcome(True, f"Right-clicked ({action.x}, {action.y}) {action.label}".strip())

        if isinstance(action, LongPressAction):
            px, py = monitor.norm_to_pixel(action.x, action.y)
            if self.on_click_visual:
                self.on_click_visual(px, py, action.label or "Long press")
            long_press_fn = getattr(self.backend, "long_press", None)
            if callable(long_press_fn):
                long_press_fn(px, py, action.duration)
            else:
                self.backend.click(px, py, clicks=1, button="left", duration=move_dur)
            self._sync_expected_cursor(px, py)
            return ExecutionOutcome(
                True,
                f"Long-pressed ({action.x}, {action.y}) for {action.duration:.1f}s {action.label}".strip(),
            )

        if isinstance(action, MoveAction):
            px, py = monitor.norm_to_pixel(action.x, action.y)
            self.backend.move_to(px, py, duration=move_dur)
            self._sync_expected_cursor(px, py)
            return ExecutionOutcome(True, f"Moved cursor to ({action.x}, {action.y})")

        if isinstance(action, DragAction):
            sx, sy = monitor.norm_to_pixel(action.start_x, action.start_y)
            ex, ey = monitor.norm_to_pixel(action.end_x, action.end_y)
            if self.on_drag_visual:
                self.on_drag_visual(sx, sy, ex, ey, action.label)
            self.backend.drag(sx, sy, ex, ey, duration=max(0.2, move_dur))
            self._sync_expected_cursor(ex, ey)
            return ExecutionOutcome(
                True,
                f"Dragged from ({action.start_x},{action.start_y}) to ({action.end_x},{action.end_y})",
            )

        if isinstance(action, TypeAction):
            if submits(action.text):
                refused = self._submit_refused()  # line breaks submit while the text goes in
                if refused is not None:
                    return refused
            if action.clear_before:
                if isinstance(self.backend, AndroidInputBackend):
                    self.backend.clear_text()
                else:
                    self.backend.hotkey([primary_modifier_key(), "a"])
                    self.backend.press("backspace")
            stopped = self._write(action.text, type_int)
            if stopped is not None:
                return stopped
            if action.press_enter:
                refused = self._submit_refused()
                if refused is not None:
                    return refused
                self.backend.press("enter")
            return ExecutionOutcome(True, f"Typed {len(action.text)} chars")

        if isinstance(action, ClipboardAction):
            if action.operation == "paste" and submits(action.text):
                refused = self._submit_refused()
                if refused is not None:
                    return refused
            set_cb = getattr(self.backend, "set_clipboard", copy_text_to_clipboard)
            copied = bool(set_cb(action.text)) if action.text else True
            if action.operation == "paste" and action.text and not copied:
                # Pasting now would insert whatever was on the clipboard before
                return self._write(action.text, type_int) or ExecutionOutcome(
                    True, f"Typed {len(action.text)} chars"
                )
            if action.operation == "paste":
                self.backend.hotkey([primary_modifier_key(), "v"])
                return ExecutionOutcome(copied, f"Pasted {len(action.text)} chars from clipboard")
            return ExecutionOutcome(copied, f"Copied {len(action.text)} chars to clipboard")

        if isinstance(action, PressKeyAction):
            self.backend.press(action.key)
            return ExecutionOutcome(True, f"Pressed key '{action.key}'")

        if isinstance(action, HotkeyAction):
            self.backend.hotkey(modifiers_first(action.keys))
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
            return self._run_shell(action.command)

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
