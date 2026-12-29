"""Core real-time computer-use agent loop for Aether Pilot v2.0.

Features:
- Hybrid 3-layer precision grounding:
  1. Chromium CDP Live DOM Bridge (`browser_*` actions — zero mouse hijack, 100% exact)
  2. Native OS / Android Accessibility Tree (`click_element`, `type_element` — 100% exact)
  3. Local Screen OCR + Normalized `0..1000` Vision coordinates
- Ground-truth OS/DOM label verification in SafetyPolicy (blocks spoofed prompt-injected labels)
- Full-duplex Gemini Live WebSocket session execution (`run_live`)
- Desktop (Windows/macOS/Linux) AND Android ADB pilot modes
- External MCP (Model Context Protocol) tool calling with clean teardown
- Jarvis TTS spoken replies with instant barge-in cancellation
- Perceptual dHash stuck-screen detection & 0600 JSONL audit trail
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Hashable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING, Any, Optional, TypeVar

from aether_pilot.accessibility import (
    UIElementSnapshot,
    capture_accessibility_snapshot,
    focused_control_name,
)
from aether_pilot.actions import (
    AgentPlan,
    AnnotateAction,
    AskUserAction,
    BrowserClickAction,
    BrowserNavigateAction,
    BrowserReadAction,
    BrowserTypeAction,
    CallMCPAction,
    ClearAnnotationsAction,
    ClickAction,
    ClickElementAction,
    DoneAction,
    DoubleClickAction,
    DragAction,
    LongPressAction,
    PilotAction,
    RightClickAction,
    RunShellAction,
    ScrollAction,
    TypeAction,
    TypeElementAction,
    WaitAction,
)
from aether_pilot.android import AndroidInputBackend, AndroidScreenCapture
from aether_pilot.audit_log import AuditLogger, redact_secrets
from aether_pilot.browser_bridge import (
    BrowserBridgeError,
    BrowserCDPBridge,
    DOMSnapshot,
)
from aether_pilot.config import ActionSpeed, AetherConfig, ProviderName, TargetMode
from aether_pilot.executor import ActionExecutor, ExecutionOutcome, UserTakeoverError
from aether_pilot.focus import FocusedWindow, WindowKind, give_back
from aether_pilot.mcp_client import MCPError, MCPManager
from aether_pilot.ocr import (
    extract_screen_ocr,
    format_ocr_elements_for_prompt,
    is_ocr_available,
)
from aether_pilot.own_windows import OwnWindows
from aether_pilot.providers import (
    BaseProvider,
    GeminiLiveSession,
    LiveSessionConfig,
    StepHistoryItem,
    create_provider,
)
from aether_pilot.providers.base import stream_of
from aether_pilot.providers.streaming import PlanStream
from aether_pilot.safety import RiskLevel, SafetyPolicy, SafetyVerdict, Scene
from aether_pilot.screen import Glance, ScreenCapture, ScreenFrame
from aether_pilot.tts import JarvisSpeaker
from aether_pilot.typed_lines import TypedLines, enters_text, moves_keyboard, pressed_keys

if TYPE_CHECKING:
    from aether_pilot.live import AudioFactory, LiveRunner

_T = TypeVar("_T")

# Something that Enter or Space presses, as opposed to a text field
_FOCUSED_BUTTON = (
    ":focus:is(button, a, summary, input[type=submit], input[type=button], input[type=reset],"
    " [role=button], [role=link], [role=menuitem], [role=option], [role=tab])"
)


class AgentState(str, Enum):
    IDLE = "idle"
    RUNNING = "running"
    PAUSED = "paused"
    WAITING_CONFIRMATION = "waiting_confirmation"
    WAITING_USER = "waiting_user"


class EventKind(str, Enum):
    STATE = "state"
    THOUGHT = "thought"
    SPOKEN = "spoken"
    ACTION = "action"
    CONFIRM_REQUEST = "confirm_request"
    ASK_USER = "ask_user"
    DONE = "done"
    ERROR = "error"


@dataclass
class AgentEvent:
    kind: EventKind
    message: str
    step: int = 0
    state: Optional[AgentState] = None
    metadata: dict = field(default_factory=dict)


EventCallback = Callable[[AgentEvent], None]
ConfirmCallback = Callable[[PilotAction, str], Awaitable[bool]]


class AetherAgent:
    """Orchestrates screen vision, Accessibility Tree, Browser CDP, OCR, AI, MCP, TTS, and safety."""

    MAX_SETTLE_SECONDS = 1.5

    def __init__(
        self,
        config: AetherConfig,
        provider: Optional[BaseProvider] = None,
        screen: Optional[ScreenCapture] = None,
        executor: Optional[ActionExecutor] = None,
        mcp_manager: Optional[MCPManager] = None,
        browser_bridge: Optional[BrowserCDPBridge] = None,
        audit_logger: Optional[AuditLogger] = None,
        speaker: Optional[JarvisSpeaker] = None,
        on_event: Optional[EventCallback] = None,
        on_confirm: Optional[ConfirmCallback] = None,
    ) -> None:
        self.config = config
        self._provider = provider
        self.screen = screen or self._build_screen(config)
        self.executor = executor or self._build_executor(config)
        self.executor.interrupted = lambda: self.interrupted
        self.mcp_manager = mcp_manager or MCPManager(config.mcp_servers)
        self.browser_bridge = browser_bridge or BrowserCDPBridge(
            host=config.cdp_host,
            port=config.cdp_port,
        )
        self.audit = audit_logger or AuditLogger(
            enabled=config.enable_audit_log,
            secrets=config.all_secrets(),
        )
        self.speaker = speaker or JarvisSpeaker(config)
        self.safety = SafetyPolicy(
            confirm_risky_actions=config.confirm_risky_actions,
            allow_shell_tool=config.allow_shell_tool,
            click_approval_mode=config.click_approval_mode,
        )
        self.on_event = on_event
        self.on_confirm = on_confirm

        self.state = AgentState.IDLE
        self.history: list[StepHistoryItem] = []
        self._steering_queue: list[str] = []
        self._stop_event = asyncio.Event()
        self._interrupt_event = asyncio.Event()  # abandon the current request or plan
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._mcp_started = False
        self._ocr_cache = ("", "")  # (frame hash, text): OCR is slow, the screen often unchanged
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._current_goal = ""
        self.own_windows = OwnWindows()
        self.typed = TypedLines()
        self._keys_go_to: tuple[Hashable, WindowKind] = (None, WindowKind.UNKNOWN)
        self._attempt: Optional[PilotAction] = None
        self._pending_question: Optional[tuple[str, str]] = None  # (goal, question)
        self._retired: list[Callable[[], Awaitable[None]]] = []
        self.live: Optional[LiveRunner] = None  # set while a live session runs
        self.timings: dict[str, float] = {}  # seconds spent per kind of work in this run
        self._screen_before: Optional[Glance] = None  # just before the last action
        self._page_may_load = False
        self._always_moving = False
        self._had_trouble = False  # something went wrong since the model last looked

    def _on_loop(self, fn: Callable[[], None]) -> None:
        """Run `fn` on the agent loop. asyncio.Event is not thread-safe: setting it from
        the UI thread would not wake a loop that is idle (e.g. while paused)."""
        loop = self._loop
        try:
            current = asyncio.get_running_loop()
        except RuntimeError:
            current = None
        if loop is None or loop is current or not loop.is_running():
            fn()
        else:
            loop.call_soon_threadsafe(fn)

    # --- Interruption: a new instruction or Stop takes effect at once ---

    @property
    def stop_requested(self) -> bool:
        return self._stop_event.is_set()

    @property
    def is_running(self) -> bool:
        return self.state == AgentState.RUNNING

    @property
    def interrupted(self) -> bool:
        return self._stop_event.is_set() or self._interrupt_event.is_set()

    def interrupt(self) -> None:
        """Abandon whatever is being planned, awaited or executed right now."""
        self._on_loop(self._interrupt_event.set)

    def clear_interrupt(self) -> None:
        if not self._stop_event.is_set():
            self._interrupt_event.clear()

    def clear_stop(self) -> None:
        """The user allows work to go on after Stop."""
        self._stop_event.clear()
        self._interrupt_event.clear()

    def take_steering(self) -> list[str]:
        notes, self._steering_queue = self._steering_queue, []
        return notes

    async def wait_until_resumed(self) -> None:
        await self._resume_event.wait()

    async def unless_interrupted(self, awaitable: Awaitable[_T]) -> Optional[_T]:
        """Await something, giving up (and returning None) as soon as we are interrupted."""
        task = asyncio.ensure_future(awaitable)
        waiter = asyncio.ensure_future(self._interrupt_event.wait())
        try:
            await asyncio.wait({task, waiter}, return_when=asyncio.FIRST_COMPLETED)
            return task.result() if task.done() else None
        finally:
            task.cancel()
            waiter.cancel()
            await asyncio.gather(task, waiter, return_exceptions=True)

    async def abandon(self, task: asyncio.Task) -> None:
        """End work that is under way. Cancelling alone would leave its thread typing."""
        if not task.done():
            self.interrupt()
            await asyncio.wait({task}, timeout=1.0)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.clear_interrupt()

    async def _begin_run(self, goal: str) -> str:
        """Reset run state; fold an answer to a pending ask_user back into its goal."""
        self._loop = asyncio.get_running_loop()
        self._steering_queue.clear()  # meant for an earlier run that ended before reading it
        self._stop_event.clear()
        self._interrupt_event.clear()
        self._resume_event.set()
        self.typed.new_task()
        self.executor.reset_takeover()
        self.timings = {}
        await self._close_retired()
        if self._pending_question is not None:
            prev_goal, question = self._pending_question
            self._pending_question = None
            goal = f"{prev_goal}\n(You asked: {question} -- user replied: {goal})"
        return goal

    async def begin_remote(self, message: str) -> None:
        """Get ready for actions chosen by an MCP client instead of our own provider."""
        await self._begin_run("")
        self.audit.log("mcp_session_start", message=message)
        self.emit(EventKind.STATE, message, state=AgentState.RUNNING)

    async def _close_retired(self) -> None:
        retired, self._retired = self._retired, []
        for closer in retired:
            try:
                await closer()
            except Exception:
                pass

    @staticmethod
    def _build_screen(config: AetherConfig) -> ScreenCapture:
        if config.target_mode == TargetMode.ANDROID:
            return AndroidScreenCapture(
                serial=config.android_serial,
                max_width=min(config.capture_max_width, 720),
                jpeg_quality=config.capture_jpeg_quality,
            )
        return ScreenCapture(
            monitor_index=config.monitor_index,
            max_width=config.capture_max_width,
            jpeg_quality=config.capture_jpeg_quality,
        )

    @staticmethod
    def _build_executor(config: AetherConfig) -> ActionExecutor:
        if config.target_mode == TargetMode.ANDROID:
            return ActionExecutor(
                config=config,
                backend=AndroidInputBackend(serial=config.android_serial),
            )
        return ActionExecutor(config=config)

    def reload_config(self, config: AetherConfig) -> None:
        prev_target = self.config.target_mode
        prev_serial = self.config.android_serial
        prev_mcp = self.config.mcp_servers
        prev_cdp = (self.config.cdp_host, self.config.cdp_port)

        self.config = config
        if self._provider is not None:
            self._retired.append(self._provider.aclose)
        self._provider = None

        previous, self.screen = self.screen, self._build_screen(config)
        self.screen.own_window, self.screen.own_marks = previous.own_window, previous.own_marks
        self.executor.config = config
        if config.target_mode == TargetMode.ANDROID:
            if prev_target != TargetMode.ANDROID or prev_serial != config.android_serial:
                self.executor.set_backend(AndroidInputBackend(serial=config.android_serial))
        elif prev_target == TargetMode.ANDROID:
            self.executor.set_backend(None)

        if (config.cdp_host, config.cdp_port) != prev_cdp:
            self.browser_bridge = BrowserCDPBridge(host=config.cdp_host, port=config.cdp_port)

        self.executor.takeover.threshold_px = config.mouse_takeover_threshold_px
        self.safety = SafetyPolicy(
            confirm_risky_actions=config.confirm_risky_actions,
            allow_shell_tool=config.allow_shell_tool,
            click_approval_mode=config.click_approval_mode,
        )
        self.audit.enabled = config.enable_audit_log
        self.audit.update_secrets(config.all_secrets())
        self.speaker.reload_config(config)

        if prev_mcp != config.mcp_servers:
            self._retired.append(self.mcp_manager.close_all)
            self.mcp_manager = MCPManager(config.mcp_servers)
            self._mcp_started = False

    @property
    def provider(self) -> BaseProvider:
        if self._provider is None:
            self._provider = create_provider(self.config)
        return self._provider

    async def close(self) -> None:
        """Cleanly release HTTP clients, TTS child process, Browser handle, and stdio MCP servers."""
        self.speaker.stop()
        self.browser_bridge.close()
        await self._close_retired()
        if self._provider is not None:
            await self._provider.aclose()
        await self.mcp_manager.close_all()
        self._mcp_started = False

    def emit(
        self,
        kind: EventKind,
        message: str,
        step: int = 0,
        state: Optional[AgentState] = None,
        **metadata,
    ) -> None:
        if state is not None:
            self.state = state
        if kind == EventKind.ERROR:
            self._had_trouble = True
        safe_msg = redact_secrets(message, self.config.all_secrets())
        if self.on_event:
            self.on_event(
                AgentEvent(
                    kind=kind,
                    message=safe_msg,
                    step=step,
                    state=self.state,
                    metadata=metadata,
                )
            )

    def steer(self, instruction: str) -> None:
        """Inject a live mid-task redirection from voice or text."""
        text = instruction.strip()
        if text:
            self.speaker.stop()

            def _apply() -> None:
                self._steering_queue.append(text)
                self._interrupt_event.set()

            self._on_loop(_apply)
            self.audit.log("user_steer", instruction=text)
            self.emit(EventKind.SPOKEN, f"Redirected: {text}")
            if self.state == AgentState.PAUSED:
                self.resume()

    def pause(self, reason: str = "Paused by user.") -> None:
        if self.state != AgentState.RUNNING:
            return  # nothing to pause; an open confirmation is already waiting
        self.speaker.stop()
        self._on_loop(self._resume_event.clear)
        self.audit.log("agent_paused", reason=reason)
        self.emit(EventKind.STATE, reason, state=AgentState.PAUSED)

    def resume(self) -> None:
        if self.state != AgentState.PAUSED:
            return
        self.executor.reset_takeover()
        self._on_loop(self._resume_event.set)
        self.audit.log("agent_resumed")
        self.emit(EventKind.STATE, "Resuming...", state=AgentState.RUNNING)

    def stop(self, reason: str = "Stopped.") -> None:
        self.speaker.stop()
        self._pending_question = None
        self._stop_event.set()  # only ever polled, so safe to set directly
        self.interrupt()
        self._on_loop(self._resume_event.set)
        self.audit.log("agent_stopped", reason=reason)
        self.emit(EventKind.STATE, reason, state=AgentState.IDLE)

    def clear_memory(self) -> None:
        self.history.clear()
        self._pending_question = None
        self._steering_queue.clear()

    async def _ensure_mcp_ready(self) -> str:
        if not self._mcp_started and self.config.mcp_servers:
            try:
                await self.mcp_manager.start_all()
            except Exception as exc:
                self.emit(EventKind.ERROR, f"MCP startup warning: {exc}")
            self._mcp_started = True
        return self.mcp_manager.format_tools_prompt()

    async def _capture_ax(self, frame: ScreenFrame) -> UIElementSnapshot:
        if not self.config.enable_accessibility_tree:
            return UIElementSnapshot()
        return await asyncio.to_thread(
            capture_accessibility_snapshot,
            frame.monitor,
            is_android=(self.config.target_mode == TargetMode.ANDROID),
            android_serial=self.config.android_serial,
        )

    async def _extract_ocr_prompt(self, frame: ScreenFrame) -> str:
        if not self.config.enable_ocr_context or not is_ocr_available():
            return ""
        if self._ocr_cache[0] != frame.sha256:
            elements = await asyncio.to_thread(extract_screen_ocr, frame.jpeg_bytes)
            self._ocr_cache = (frame.sha256, format_ocr_elements_for_prompt(elements))
        return self._ocr_cache[1]

    async def collect_semantic_grounding(
        self,
        frame: ScreenFrame,
    ) -> tuple[UIElementSnapshot, DOMSnapshot, str]:
        """Gather Native Accessibility Tree, Live Browser CDP DOM, and Local OCR concurrently."""
        async def _get_dom() -> DOMSnapshot:
            if (
                not self.config.enable_browser_bridge
                or self.config.target_mode != TargetMode.DESKTOP
            ):
                return DOMSnapshot()
            return await self.browser_bridge.capture_dom_snapshot()

        ui_snap, dom_snap, ocr_str = await asyncio.gather(
            self._capture_ax(frame),
            _get_dom(),
            self._extract_ocr_prompt(frame),
        )

        sections = [
            s
            for s in (
                dom_snap.format_for_prompt(),
                ui_snap.format_for_prompt(),
                ocr_str,
            )
            if s
        ]
        return ui_snap, dom_snap, "\n\n".join(sections)

    @staticmethod
    def _resolve_ground_truth_label(
        action: PilotAction,
        ui_snap: UIElementSnapshot,
        dom_snap: DOMSnapshot,
        current_ui: Optional[UIElementSnapshot] = None,
    ) -> str:
        """Look up the real OS Accessibility or Browser DOM label to defeat spoofed labels."""
        if isinstance(action, (ClickElementAction, TypeElementAction)):
            ui_el = ui_snap.get(action.element_id)
            if ui_el is not None:
                return ui_el.name
        elif isinstance(action, (BrowserClickAction, BrowserTypeAction)) and action.dom_id is not None:
            dom_el = dom_snap.get(action.dom_id)
            if dom_el is not None:
                return f"{dom_el.label}\n{dom_el.href}".strip()
        elif isinstance(
            action, (ClickAction, DoubleClickAction, RightClickAction, LongPressAction)
        ):
            hit = (current_ui or ui_snap).element_at(action.x, action.y)
            if hit is not None:
                return hit.name
        return ""

    @staticmethod
    def _pointer_target(action: PilotAction, ui_snap: UIElementSnapshot) -> Optional[tuple[int, int]]:
        """Where on the screen this action clicks, if it does."""
        if isinstance(action, (ClickElementAction, TypeElementAction)):
            element = ui_snap.get(action.element_id)
            return (element.x, element.y) if element is not None else None
        if isinstance(action, (ClickAction, DoubleClickAction, RightClickAction, LongPressAction)):
            return action.x, action.y
        return None

    @staticmethod
    def _name_at(target: tuple[int, int], snapshot: UIElementSnapshot) -> Optional[str]:
        element = snapshot.element_at(*target)
        return element.name if element is not None else None

    async def _names_of(
        self,
        action: PilotAction,
        ui_snap: UIElementSnapshot,
        dom_snap: DOMSnapshot,
        current_ui: UIElementSnapshot,
    ) -> str:
        """The real names of what this would press or fill in, one per line."""
        names = self._resolve_ground_truth_label(action, ui_snap, dom_snap, current_ui).splitlines()
        if isinstance(action, (BrowserClickAction, BrowserTypeAction)):
            # The page may have changed this element since it was listed
            selector = action.selector
            if action.dom_id is not None:
                selector = f'[data-aether-id="{action.dom_id}"]'
            if selector:
                names += (await self.browser_bridge.describe_selector(selector)).splitlines()
        return "\n".join(dict.fromkeys(name for name in names if name))

    async def _read_scene(
        self,
        action: PilotAction,
        frame: ScreenFrame,
        ui_snap: UIElementSnapshot,
        dom_snap: DOMSnapshot,
        current_ui: UIElementSnapshot,
        stale: bool = False,
    ) -> Scene:
        """Ask the system what this mouse or keyboard action would land on."""
        keys = pressed_keys(action)
        uses_keyboard = bool(keys) or enters_text(action)
        points: list[tuple[int, int]] = []
        if isinstance(action, DragAction):
            points = [(action.start_x, action.start_y), (action.end_x, action.end_y)]
        elif isinstance(action, ScrollAction) and action.x is not None and action.y is not None:
            points = [(action.x, action.y)]
        elif (target := self._pointer_target(action, ui_snap)) is not None:
            points = [target]
        elif not (uses_keyboard or isinstance(action, ScrollAction)):
            return Scene()

        if self.config.target_mode == TargetMode.ANDROID:
            if stale and uses_keyboard and self.config.enable_accessibility_tree:
                current_ui = await self._capture_ax(frame)  # an earlier action may have opened it
            phone_app = FocusedWindow(app=current_ui.window_title)
            self._keys_go_to = self._keyboard(phone_app)
            return self._scene_in(phone_app)

        pixels = [frame.monitor.norm_to_pixel(x, y) for x, y in points]
        if isinstance(action, ScrollAction) and not pixels:
            pixels = [self.executor.backend.position()]
        focus = await self._note_focus()
        own_focus = self.own_windows.is_own_process(focus.pid)
        own_window = (uses_keyboard and own_focus) or (
            bool(pixels) and await self.own_windows.covers(pixels)
        )
        scene = self._scene_in(FocusedWindow() if own_focus else focus, own_window)
        if points and not uses_keyboard:  # a right click pastes in a terminal, active or not
            target = await asyncio.to_thread(self._window_at, *pixels[-1])
            if target.kind != WindowKind.UNKNOWN:
                scene = self._scene_in(target, own_window)
        if keys & {"enter", "space"} and scene.kind not in (WindowKind.TERMINAL, WindowKind.EDITOR):
            names = []
            if dom_snap.elements:
                names.append(await self.browser_bridge.describe_selector(_FOCUSED_BUTTON))
            if self.config.enable_accessibility_tree:
                names.append(await asyncio.to_thread(focused_control_name))
            scene = replace(scene, focused_control="\n".join(n for n in names if n))
        return scene

    def _focused_window(self) -> FocusedWindow:
        read = getattr(self.executor, "focused_window", None)
        return read() if read is not None else FocusedWindow()

    def _window_at(self, x: int, y: int) -> FocusedWindow:
        read = getattr(self.executor, "window_at", None)
        return read(x, y) if read is not None else FocusedWindow()

    def _kind_of(self, focus: FocusedWindow) -> WindowKind:
        if self.typed.launcher_open and focus.kind in (WindowKind.OTHER, WindowKind.UNKNOWN):
            return WindowKind.LAUNCHER
        return focus.kind

    def _scene_in(self, focus: FocusedWindow, own_window: bool = False) -> Scene:
        line = self.typed.in_window(*self._keyboard(focus))
        return Scene(
            own_window=own_window,
            kind=self._kind_of(focus),
            app=focus.app,
            typed=line.parts,
            unsure=line.unsure,
            clipboard=self.typed.clipboard,
        )

    def _allowed_there(
        self, action: PilotAction, label: str, approved: Optional[SafetyVerdict]
    ) -> bool:
        """Whether the keys may still be submitted, now that the text is in.

        A program started by an earlier action can open while the text is being typed. What was
        fine in a chat box, or approved for one program, must not run in that one.
        """
        if self.config.target_mode == TargetMode.ANDROID:
            return True  # reading the phone's screen takes seconds; `_read_scene` just did
        focus = self._focused_window()
        if self.own_windows.is_own_process(focus.pid):
            return False
        now = self.safety.evaluate(action, label, self._scene_in(focus))
        if now.level == RiskLevel.SAFE or (approved is not None and now.reason == approved.reason):
            return True
        self.typed.doubt(action, *self._keyboard(focus))  # part of the text may be there
        return False

    async def _follow_keys(self, action: PilotAction) -> None:
        """Keep track of the text that the next Enter would submit."""
        if moves_keyboard(action) and self.config.target_mode != TargetMode.ANDROID:
            await self._note_focus()
        self.typed.follow(action, *self._keys_go_to)

    async def _note_focus(self) -> FocusedWindow:
        focus = await asyncio.to_thread(self._focused_window)
        self._keys_go_to = self._keyboard(focus)
        return focus

    def _keyboard(self, focus: FocusedWindow) -> tuple[Hashable, WindowKind]:
        """How `self.typed` tells this window from the others."""
        return focus.handle or focus.pid or focus.app or None, self._kind_of(focus)

    async def execute_plan(
        self,
        plan: AgentPlan,
        frame: ScreenFrame,
        ui_snap: UIElementSnapshot,
        dom_snap: DOMSnapshot,
        step: int,
        latency_ms: int,
        live: bool = False,
        stream: Optional[PlanStream] = None,
    ) -> tuple[Optional[str], bool]:
        """Validate & execute a plan's actions. Returns (terminal_result, had_ui_effect).

        `live` means time has passed since `ui_snap` was taken, so targets are re-checked
        before the first action too. With `stream`, `plan` is still being written.
        """
        announced: set[EventKind] = set()

        def announce() -> None:
            for kind, text in (
                (EventKind.THOUGHT, plan.thought),
                (EventKind.SPOKEN, plan.spoken_reply),
            ):
                if text and kind not in announced:
                    announced.add(kind)
                    self.emit(kind, text, step=step, latency_ms=latency_ms)
                    if kind == EventKind.SPOKEN:
                        self.speaker.speak(text)

        announce()
        if not plan.actions:
            summary = plan.spoken_reply or "No further actions."
            self.emit(EventKind.DONE, summary, step=step, state=AgentState.IDLE)
            return summary, False

        step_summaries: list[str] = []
        last_observation = ""
        performed_ui_mutation = False
        current_ui = ui_snap  # newest known screen; `ui_snap` is what the model planned on
        stale = live
        watched = live  # whether changes since the model looked have been checked

        async for action in self._plan_actions(plan, stream):
            if not self._resume_event.is_set():  # paused while planning or between actions
                await self._resume_event.wait()
                stale = True
            if self.interrupted or action is None:
                step_summaries.append("Remaining actions skipped: interrupted by the user")
                break
            announce()

            # Pre-validate element existence on semantic Accessibility actions
            if isinstance(action, (ClickElementAction, TypeElementAction)):
                if ui_snap.get(action.element_id) is None:
                    msg = (
                        f"Accessibility element #{action.element_id} not found; "
                        "check updated tree or use coordinates."
                    )
                    last_observation = msg
                    step_summaries.append(msg)
                    self.emit(EventKind.ERROR, msg, step=step)
                    continue

            # DOM ids are only meaningful against the snapshot whose labels were checked
            if (
                isinstance(action, (BrowserClickAction, BrowserTypeAction))
                and action.dom_id is not None
                and dom_snap.get(action.dom_id) is None
            ):
                msg = f"DOM element #{action.dom_id} not in the current page; check the updated list."
                last_observation = msg
                step_summaries.append(msg)
                self.emit(EventKind.ERROR, msg, step=step)
                continue

            # An earlier action may have opened something over this target: never click blindly
            target = self._pointer_target(action, ui_snap)
            if target is not None and not (stale or watched):
                stale = await self._changed_around(target, frame)
                watched = True
            if target is not None and stale and self.config.enable_accessibility_tree:
                if performed_ui_mutation:
                    await self.settle()
                newest = await self._capture_ax(frame)
                by_id = isinstance(action, (ClickElementAction, TypeElementAction))
                if (
                    current_ui.elements
                    and (by_id or performed_ui_mutation)
                    and self._name_at(target, current_ui) != self._name_at(target, newest)
                ):
                    last_observation = (
                        "The screen changed before this action, so it and the rest were skipped. "
                        "Look at the screen again."
                    )
                    step_summaries.append(last_observation)
                    self.emit(EventKind.ERROR, last_observation, step=step)
                    break
                current_ui = newest
                stale = False
                if self.interrupted:
                    continue

            resolved_label = await self._names_of(action, ui_snap, dom_snap, current_ui)
            scene = await self._read_scene(action, frame, ui_snap, dom_snap, current_ui, stale)
            verdict = self.safety.evaluate(action, resolved_label=resolved_label, scene=scene)
            approved: Optional[SafetyVerdict] = None
            self.audit.log(
                "action_evaluated",
                step=step,
                action_type=action.type.value,
                resolved_label=resolved_label,
                verdict=verdict.level.value,
                reason=verdict.reason,
            )

            if verdict.level == RiskLevel.BLOCKED:
                last_observation = f"BLOCKED: {verdict.reason}"
                step_summaries.append(last_observation)
                self.emit(EventKind.ERROR, verdict.reason, step=step)
                continue

            if verdict.level == RiskLevel.CONFIRM:
                asked_in = await asyncio.to_thread(self._focused_window)
                preview_meta = {}
                if isinstance(
                    action,
                    (ClickAction, DoubleClickAction, RightClickAction, LongPressAction),
                ):
                    px, py = frame.monitor.norm_to_pixel(action.x, action.y)
                    preview_meta = {
                        "preview_x": px,
                        "preview_y": py,
                        "preview_label": action.label,
                    }
                elif isinstance(action, (ClickElementAction, TypeElementAction)):
                    ui_el = ui_snap.get(action.element_id)
                    if ui_el is not None:
                        px, py = frame.monitor.norm_to_pixel(ui_el.x, ui_el.y)
                        preview_meta = {
                            "preview_x": px,
                            "preview_y": py,
                            "preview_label": ui_el.name,
                        }
                elif isinstance(action, DragAction):
                    px, py = frame.monitor.norm_to_pixel(action.start_x, action.start_y)
                    preview_meta = {
                        "preview_x": px,
                        "preview_y": py,
                        "preview_label": action.label,
                    }

                self.emit(
                    EventKind.CONFIRM_REQUEST,
                    verdict.reason,
                    step=step,
                    state=AgentState.WAITING_CONFIRMATION,
                    **preview_meta,
                )
                allowed = False
                if self.on_confirm is not None:
                    allowed = bool(
                        await self.unless_interrupted(self.on_confirm(action, verdict.reason))
                    )
                self.audit.log(
                    "user_confirmation",
                    step=step,
                    action_type=action.type.value,
                    approved=allowed,
                )
                if self._stop_event.is_set():
                    break
                self.emit(EventKind.STATE, "Continuing...", step=step, state=AgentState.RUNNING)
                if self._interrupt_event.is_set():
                    continue  # a new instruction replaces the action, even if it was approved
                if not allowed:
                    last_observation = f"User declined action: {verdict.reason}"
                    self._had_trouble = True
                    step_summaries.append(last_observation)
                    continue
                # Reaching for the Allow button moved the mouse; that is not a takeover
                self.executor.reset_takeover()
                approved = verdict
                if self.config.target_mode != TargetMode.ANDROID:
                    await asyncio.to_thread(give_back, asked_in)
                # The answer is about what the user saw, which may be gone by now
                names = await self._names_of(action, ui_snap, dom_snap, current_ui)
                changed = names != resolved_label
                if target is not None and self.config.enable_accessibility_tree:
                    newest = await self._capture_ax(frame)
                    if newest.elements and current_ui.elements:
                        changed = changed or self._name_at(target, current_ui) != self._name_at(
                            target, newest
                        )
                        current_ui = newest
                scene = await self._read_scene(action, frame, ui_snap, dom_snap, current_ui, stale)
                now = self.safety.evaluate(action, resolved_label=resolved_label, scene=scene)
                if changed or (now.level != RiskLevel.SAFE and now.reason != verdict.reason):
                    last_observation = (
                        "The screen changed while the user was deciding, so nothing was done. "
                        f"Look at the screen again. ({now.reason})"
                    )
                    step_summaries.append(last_observation)
                    self.emit(EventKind.ERROR, last_observation, step=step)
                    break

            self._attempt = action
            self.executor.may_submit = partial(self._allowed_there, action, resolved_label, approved)

            # --- A. Direct Browser CDP DOM Execution ---
            if isinstance(
                action,
                (
                    BrowserNavigateAction,
                    BrowserClickAction,
                    BrowserTypeAction,
                    BrowserReadAction,
                ),
            ):
                try:
                    if isinstance(action, BrowserNavigateAction):
                        msg = await self._in_browser(
                            self.browser_bridge.navigate(
                                action.url, launch_if_needed=action.launch_if_needed
                            )
                        )
                        # Check later actions in this plan against the new page's real labels
                        dom_snap = await self.browser_bridge.capture_dom_snapshot()
                        performed_ui_mutation = True
                    elif isinstance(action, BrowserClickAction):
                        msg = await self._in_browser(
                            self.browser_bridge.click_dom(
                                dom_id=action.dom_id, selector=action.selector
                            )
                        )
                        self._page_may_load = True
                        performed_ui_mutation = True
                    elif isinstance(action, BrowserTypeAction):
                        msg = await self._in_browser(
                            self.browser_bridge.type_dom(
                                text=action.text,
                                dom_id=action.dom_id,
                                selector=action.selector,
                                clear_before=action.clear_before,
                                press_enter=action.press_enter,
                            )
                        )
                        self._page_may_load = action.press_enter
                        performed_ui_mutation = True
                    else:
                        page_text = await self._in_browser(
                            self.browser_bridge.read_page_text(action.max_chars)
                        )
                        last_observation = page_text[:1500]
                        msg = f"Read {len(page_text)} chars from active browser tab"

                    step_summaries.append(msg)
                    self.audit.log("browser_action_executed", step=step, action_type=action.type.value, message=msg)
                    self.emit(EventKind.ACTION, msg, step=step)
                except BrowserBridgeError as exc:
                    if self.interrupted:
                        continue
                    last_observation = f"Browser CDP error: {exc}"
                    step_summaries.append(last_observation)
                    self.emit(EventKind.ERROR, str(exc), step=step)
                continue

            # --- B. Native OS / Android Accessibility Element Execution ---
            if isinstance(action, ClickElementAction):
                ui_el = ui_snap.get(action.element_id)
                assert ui_el is not None
                lbl = f"#{ui_el.elem_id} {ui_el.name}"
                if action.button == "right":
                    concrete: PilotAction = RightClickAction(x=ui_el.x, y=ui_el.y, label=lbl)
                elif action.button == "double":
                    concrete = DoubleClickAction(x=ui_el.x, y=ui_el.y, label=lbl)
                else:
                    concrete = ClickAction(x=ui_el.x, y=ui_el.y, label=lbl)

                try:
                    outcome = await self._acting(
                        asyncio.to_thread(self.executor.execute, concrete, frame.monitor)
                    )
                except UserTakeoverError as exc:
                    self.typed.doubt(self._attempt, *self._keys_go_to)
                    self.pause(str(exc))
                    await self._resume_event.wait()
                    break

                if not outcome.ok:
                    last_observation = self._report_failure(outcome, step, step_summaries)
                    break
                performed_ui_mutation = stale = True
                await self._follow_keys(action)
                step_summaries.append(outcome.message)
                self.audit.log("ax_click_executed", step=step, element_id=ui_el.elem_id, label=ui_el.name)
                self.emit(EventKind.ACTION, outcome.message, step=step)
                continue

            if isinstance(action, TypeElementAction):
                ui_el = ui_snap.get(action.element_id)
                assert ui_el is not None
                lbl = f"#{ui_el.elem_id} {ui_el.name}"
                try:
                    outcome = await asyncio.to_thread(
                        self.executor.execute,
                        ClickAction(x=ui_el.x, y=ui_el.y, label=lbl),
                        frame.monitor,
                    )
                    if outcome.ok:
                        outcome = await self._acting(
                            asyncio.to_thread(
                                self.executor.execute,
                                TypeAction(
                                    text=action.text,
                                    press_enter=action.press_enter,
                                    clear_before=action.clear_before,
                                ),
                                frame.monitor,
                            )
                        )
                except UserTakeoverError as exc:
                    self.typed.doubt(self._attempt, *self._keys_go_to)
                    self.pause(str(exc))
                    await self._resume_event.wait()
                    break

                if not outcome.ok:
                    last_observation = self._report_failure(outcome, step, step_summaries)
                    break
                performed_ui_mutation = stale = True
                await self._follow_keys(action)
                msg = f"Typed {len(action.text)} chars into element #{ui_el.elem_id} ({ui_el.name})"
                step_summaries.append(msg)
                self.audit.log("ax_type_executed", step=step, element_id=ui_el.elem_id, label=ui_el.name)
                self.emit(EventKind.ACTION, msg, step=step)
                continue

            # --- C. Async MCP Tool Execution ---
            if isinstance(action, CallMCPAction):
                try:
                    mcp_out = await self.unless_interrupted(
                        self.mcp_manager.call(action.server, action.tool, action.arguments)
                    )
                    if mcp_out is None:
                        continue
                    last_observation = mcp_out[:500]
                    msg = f"Called MCP {action.server}.{action.tool}"
                    step_summaries.append(msg)
                    self.audit.log("mcp_executed", step=step, server=action.server, tool=action.tool)
                    self.emit(EventKind.ACTION, msg, step=step)
                except (MCPError, OSError) as exc:  # OSError: the server process died
                    last_observation = f"MCP error: {exc}"
                    step_summaries.append(last_observation)
                    self.emit(EventKind.ERROR, str(exc), step=step)
                continue

            # --- D. Universal Vision / OS Input Execution ---
            try:
                running = asyncio.to_thread(self.executor.execute, action, frame.monitor)
                if isinstance(action, WaitAction):
                    outcome = await self.unless_interrupted(running)
                    if outcome is None:
                        continue
                else:
                    outcome = await self._acting(running)
            except UserTakeoverError as exc:
                self.typed.doubt(self._attempt, *self._keys_go_to)
                self.pause(str(exc))
                await self._resume_event.wait()
                break

            if not outcome.ok and not isinstance(action, RunShellAction):
                last_observation = self._report_failure(outcome, step, step_summaries)
                break

            if not isinstance(action, (WaitAction, AnnotateAction, ClearAnnotationsAction)):
                performed_ui_mutation = stale = True
            await self._follow_keys(action)

            step_summaries.append(outcome.message)
            if outcome.shell_output:
                last_observation = outcome.shell_output[:500]
            self.audit.log(
                "action_executed",
                step=step,
                action_type=action.type.value,
                ok=outcome.ok,
                message=outcome.message,
            )
            self.emit(EventKind.ACTION, outcome.message, step=step)

            if outcome.needs_user_input or outcome.finished:
                self._record_step(step, plan, step_summaries, last_observation, latency_ms)

            if outcome.needs_user_input:
                self._pending_question = (self._current_goal, outcome.message)
                self.emit(
                    EventKind.ASK_USER,
                    outcome.message,
                    step=step,
                    state=AgentState.WAITING_USER,
                )
                return outcome.message, performed_ui_mutation

            if outcome.finished:
                self.emit(EventKind.DONE, outcome.message, step=step, state=AgentState.IDLE)
                return outcome.message, performed_ui_mutation
        else:
            if stream is not None and stream.error is not None:
                last_observation = f"The rest of the plan could not be read: {str(stream.error)[:300]}"
                step_summaries.append(last_observation)
                self.emit(EventKind.ERROR, last_observation, step=step)

        announce()
        self._record_step(step, plan, step_summaries, last_observation, latency_ms)
        return None, performed_ui_mutation

    async def _plan_actions(
        self, plan: AgentPlan, stream: Optional[PlanStream]
    ) -> AsyncIterator[Optional[PilotAction]]:
        """Yield each action, waiting for those still being written; None means interrupted."""
        index = 0
        while True:
            if stream is not None:
                with self._timed("model"):
                    more = await self.unless_interrupted(stream.has(index))
                if more is None:
                    yield None
                    return
            if index >= len(plan.actions):
                return
            action = plan.actions[index]
            index += 1
            if stream is not None and isinstance(action, (DoneAction, AskUserAction)):
                await self.unless_interrupted(stream.finished())  # may still say something
            yield action

    # --- Watching the screen ------------------------------------------------

    @contextmanager
    def _timed(self, part: str) -> Iterator[None]:
        """Add up where a task spends its time, so slowness can be explained."""
        started = time.monotonic()
        try:
            yield
        finally:
            self.timings[part] = self.timings.get(part, 0.0) + time.monotonic() - started

    async def peek(self) -> Optional[Glance]:
        """Take a quick look at the screen; None where only full screenshots are possible."""
        peek = getattr(self.screen, "peek", None)
        if peek is None:
            return None
        try:
            return await asyncio.to_thread(peek)
        except Exception:  # no usable screen; the next real capture reports why
            return None

    async def _acting(self, action: Awaitable[_T]) -> _T:
        """Perform an action, remembering what the screen looked like just before it."""
        look = asyncio.create_task(self.peek())
        try:
            return await action
        finally:
            self._screen_before = await look

    async def _in_browser(self, action: Awaitable[str]) -> str:
        """Use the page. Stop and new instructions do not wait for one that loads slowly."""
        done = await self.unless_interrupted(self._acting(action))
        if done is None:
            raise BrowserBridgeError("Interrupted by the user.")
        return done

    async def _changed_around(self, target: tuple[int, int], frame: ScreenFrame) -> bool:
        """Did anything near this point change while the model was thinking?"""
        now = await self.peek() if frame.glance is not None else None
        return now is not None and now.differs_from(frame.glance, around=target)

    async def settle(self) -> None:
        """Wait until the screen has reacted to the last action and come to rest.

        Looking too early shows the model a half-loaded screen, which costs a whole extra step.
        """
        with self._timed("screen"):
            await self._settle()
            if self._page_may_load and not self.interrupted:
                await self.unless_interrupted(self.browser_bridge.wait_until_loaded())
            self._page_may_load = False

    async def _settle(self) -> None:
        pace = self.config.speed_profile()
        before, self._screen_before = self._screen_before, None
        started = still_since = time.monotonic()
        moved = False
        # Something that never stops, such as a video, is not worth waiting for every time
        limit = pace["post_delay"] if self._always_moving else self.MAX_SETTLE_SECONDS
        while not self.interrupted:
            now = await self.peek()
            if now is None:
                left = pace["post_delay"] - (time.monotonic() - started)
                await self.unless_interrupted(asyncio.sleep(max(0.0, left)))
                return
            if before is not None and now.differs_from(before):
                moved = True
                still_since = time.monotonic()
            before = now
            if time.monotonic() - still_since >= (pace["quiet"] if moved else pace["post_delay"]):
                self._always_moving = False
                return
            if time.monotonic() - started >= limit:
                self._always_moving = True
                return
            await self.unless_interrupted(asyncio.sleep(0.03))

    def _report_failure(
        self, outcome: ExecutionOutcome, step: int, summaries: list[str]
    ) -> str:
        """The rest of the plan counted on this action, so the model has to plan again."""
        self.typed.doubt(self._attempt, *self._keys_go_to)
        summaries.append(outcome.message)
        self.audit.log("action_failed", step=step, message=outcome.message)
        self.emit(EventKind.ERROR, outcome.message, step=step)
        return outcome.message

    def _record_step(
        self,
        step: int,
        plan: AgentPlan,
        summaries: list[str],
        observation: str,
        latency_ms: int,
    ) -> None:
        self.history.append(
            StepHistoryItem(
                step=step,
                thought=plan.thought,
                actions_summary=summaries,
                observation=observation,
                latency_ms=latency_ms,
            )
        )

    def _can_think_briefly(self, step: int, smooth: bool) -> bool:
        """Thinking takes most of the time, so spend it where it matters."""
        if self.config.action_speed == ActionSpeed.BALANCED:
            return step > 1 and smooth
        return self.config.action_speed == ActionSpeed.FAST

    def _ask_model(self, **request: Any) -> PlanStream:
        stream_plan = getattr(self.provider, "stream_plan", None)
        return stream_plan(**request) if stream_plan else stream_of(self.provider, **request)

    def _rounded_timings(self) -> dict[str, float]:
        return {part: round(seconds, 2) for part, seconds in self.timings.items()}

    async def run(self, goal: str) -> str:
        """Run the observe-ground-plan-act loop until done, stopped, or max steps reached."""
        goal = self._current_goal = await self._begin_run(goal)
        self.audit.log(
            "session_start",
            goal=goal,
            provider=self.config.provider.value,
            model=self.config.model,
            target_mode=self.config.target_mode.value,
            ax_enabled=self.config.enable_accessibility_tree,
            cdp_enabled=self.config.enable_browser_bridge,
        )
        self.emit(EventKind.STATE, f"Working on: {goal}", state=AgentState.RUNNING)

        mcp_tools_doc = await self._ensure_mcp_ready()
        final_summary = "Stopped before completion."
        prev_mutated = False
        invalid_plans = 0
        stream: Optional[PlanStream] = None
        steering: list[str] = []  # kept for the whole task, so later steps still honour it

        try:
            for step in range(1, self.config.max_steps_per_task + 1):
                if self._stop_event.is_set():
                    break
                await self._resume_event.wait()
                if self._stop_event.is_set():
                    break

                self._interrupt_event.clear()
                new_notes = self.take_steering()
                steering = (steering + new_notes)[-10:]

                # 1. Observe screen + gather Accessibility Tree, Browser CDP DOM, & Local OCR
                with self._timed("looking"):
                    frame = await asyncio.to_thread(self.screen.capture)
                    ui_snap, dom_snap, grounding_context = await self.collect_semantic_grounding(
                        frame
                    )
                screen_unchanged = prev_mutated and (not frame.changed_from_previous)
                smooth = not (new_notes or screen_unchanged or self._had_trouble)
                self._had_trouble = False

                # 2. Plan next actions via configured multimodal provider
                t0 = time.monotonic()
                try:
                    if stream is not None:
                        await stream.aclose()
                    self.provider.fast = self._can_think_briefly(step, smooth)
                    stream = self._ask_model(
                        goal=goal,
                        frame=frame,
                        history=self.history,
                        steering_notes=steering,
                        custom_instructions=self.config.custom_instructions,
                        allow_shell=self.config.allow_shell_tool,
                        mcp_tools_doc=mcp_tools_doc,
                        ocr_context=grounding_context,
                        screen_unchanged=screen_unchanged,
                    )
                    with self._timed("model"):
                        has_action = await self.unless_interrupted(stream.has(0))
                    if has_action is False and stream.error is not None:
                        raise stream.error
                except ValueError as exc:  # malformed JSON or an invalid action from the model
                    invalid_plans += 1
                    if invalid_plans >= 3:
                        raise
                    note = f"Your previous reply was not a valid plan: {str(exc)[:300]}"
                    self.emit(EventKind.ERROR, note, step=step)
                    self.history.append(
                        StepHistoryItem(step=step, thought="", actions_summary=[note])
                    )
                    prev_mutated = False
                    continue
                if has_action is None or self.interrupted:
                    prev_mutated = False
                    continue  # plan again at once with the new instruction, or stop
                invalid_plans = 0
                latency_ms = round((time.monotonic() - t0) * 1000)

                # 3. Validate safety (with ground-truth OS/DOM labels), log audit, and execute
                terminal_result, prev_mutated = await self.execute_plan(
                    stream.plan, frame, ui_snap, dom_snap, step, latency_ms, stream=stream
                )
                if terminal_result is not None:
                    final_summary = terminal_result
                    return final_summary

                if self._stop_event.is_set():
                    break

                if prev_mutated or any(isinstance(a, CallMCPAction) for a in stream.plan.actions):
                    await self.settle()
            else:
                final_summary = f"Reached max steps ({self.config.max_steps_per_task})."
                self.emit(EventKind.DONE, final_summary, state=AgentState.IDLE)

        except Exception as exc:
            final_summary = f"Error: {exc}"
            self.audit.log("session_error", error=str(exc))
            self.emit(EventKind.ERROR, str(exc), state=AgentState.IDLE)
            raise
        finally:
            if stream is not None:
                await stream.aclose()
            self.audit.log("session_end", summary=final_summary, seconds=self._rounded_timings())
            if self.state != AgentState.WAITING_USER:
                self.state = AgentState.IDLE

        return final_summary

    async def run_live(
        self,
        goal: str = "",
        audio_factory: Optional[AudioFactory] = None,
    ) -> str:
        """Run a real-time Gemini Live session.

        With a goal it works until the goal is done; without one it stays open as a
        conversation until stopped.
        """
        from aether_pilot.live import LiveRunner

        if not goal:
            self._pending_question = None
        goal = self._current_goal = await self._begin_run(goal)
        self.emit(EventKind.STATE, "Live: connecting...", state=AgentState.RUNNING)
        final_summary = "Live session stopped."
        try:
            session = GeminiLiveSession(
                LiveSessionConfig(
                    api_key=self.config.active_api_key(ProviderName.GEMINI),
                    model=self.config.live_model,
                    goal=goal,
                    language=self.config.voice_language,
                    custom_instructions=self.config.custom_instructions,
                    allow_shell=self.config.allow_shell_tool,
                    mcp_tools_doc=await self._ensure_mcp_ready(),
                )
            )
            self.audit.log("live_session_start", goal=goal, model=self.config.live_model)
            self.live = LiveRunner(self, session, goal=goal, audio_factory=audio_factory)
            final_summary = await self.live.run()
        except Exception as exc:
            final_summary = f"Error: {exc}"
            self.audit.log("live_session_error", error=str(exc))
            self.emit(EventKind.ERROR, str(exc), state=AgentState.IDLE)
            raise
        finally:
            self.live = None
            self.audit.log("live_session_end", summary=final_summary)
            if self.state != AgentState.WAITING_USER:
                self.state = AgentState.IDLE
        return final_summary
