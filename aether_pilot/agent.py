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
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from aether_pilot.accessibility import (
    UIElementSnapshot,
    capture_accessibility_snapshot,
)
from aether_pilot.actions import (
    AgentPlan,
    AnnotateAction,
    BrowserClickAction,
    BrowserNavigateAction,
    BrowserReadAction,
    BrowserTypeAction,
    CallMCPAction,
    ClearAnnotationsAction,
    ClickAction,
    ClickElementAction,
    DoubleClickAction,
    DragAction,
    LongPressAction,
    PilotAction,
    RightClickAction,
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
from aether_pilot.config import AetherConfig, ProviderName, TargetMode
from aether_pilot.executor import ActionExecutor, UserTakeoverError
from aether_pilot.mcp_client import MCPError, MCPManager
from aether_pilot.ocr import (
    extract_screen_ocr,
    format_ocr_elements_for_prompt,
    is_ocr_available,
)
from aether_pilot.providers import (
    BaseProvider,
    GeminiLiveSession,
    LiveSessionConfig,
    StepHistoryItem,
    create_provider,
)
from aether_pilot.providers.base import build_user_prompt
from aether_pilot.safety import RiskLevel, SafetyPolicy
from aether_pilot.screen import ScreenCapture, ScreenFrame
from aether_pilot.tts import JarvisSpeaker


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
        self._resume_event = asyncio.Event()
        self._resume_event.set()
        self._mcp_started = False
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._current_goal = ""
        self._pending_question: Optional[tuple[str, str]] = None  # (goal, question)
        self._retired: list[Callable[[], Awaitable[None]]] = []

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

    async def _begin_run(self, goal: str) -> str:
        """Reset run state; fold an answer to a pending ask_user back into its goal."""
        self._loop = asyncio.get_running_loop()
        self._stop_event.clear()
        self._resume_event.set()
        self.executor.reset_takeover()
        await self._close_retired()
        if self._pending_question is not None:
            prev_goal, question = self._pending_question
            self._pending_question = None
            goal = f"{prev_goal}\n(You asked: {question} -- user replied: {goal})"
        return goal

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

        self.screen = self._build_screen(config)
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

    def _emit(
        self,
        kind: EventKind,
        message: str,
        step: int = 0,
        state: Optional[AgentState] = None,
        **metadata,
    ) -> None:
        if state is not None:
            self.state = state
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
            self._steering_queue.append(text)
            self.audit.log("user_steer", instruction=text)
            self._emit(EventKind.SPOKEN, f"Redirected: {text}")
            if self.state == AgentState.PAUSED:
                self.resume()

    def pause(self, reason: str = "Paused by user.") -> None:
        self.speaker.stop()
        self._on_loop(self._resume_event.clear)
        self.audit.log("agent_paused", reason=reason)
        self._emit(EventKind.STATE, reason, state=AgentState.PAUSED)

    def resume(self) -> None:
        self.executor.reset_takeover()
        self._on_loop(self._resume_event.set)
        self.audit.log("agent_resumed")
        self._emit(EventKind.STATE, "Resuming...", state=AgentState.RUNNING)

    def stop(self, reason: str = "Stopped.") -> None:
        self.speaker.stop()
        self._pending_question = None
        self._stop_event.set()  # only ever polled, so safe to set directly
        self._on_loop(self._resume_event.set)
        self.audit.log("agent_stopped", reason=reason)
        self._emit(EventKind.STATE, reason, state=AgentState.IDLE)

    def clear_memory(self) -> None:
        self.history.clear()
        self._pending_question = None
        self._steering_queue.clear()

    async def _ensure_mcp_ready(self) -> str:
        if not self._mcp_started and self.config.mcp_servers:
            try:
                await self.mcp_manager.start_all()
            except Exception as exc:
                self._emit(EventKind.ERROR, f"MCP startup warning: {exc}")
            self._mcp_started = True
        return self.mcp_manager.format_tools_prompt()

    async def _extract_ocr_prompt(self, frame: ScreenFrame) -> str:
        if not self.config.enable_ocr_context or not is_ocr_available():
            return ""
        elements = await asyncio.to_thread(extract_screen_ocr, frame.jpeg_bytes)
        return format_ocr_elements_for_prompt(elements)

    async def _collect_semantic_grounding(
        self,
        frame: ScreenFrame,
    ) -> tuple[UIElementSnapshot, DOMSnapshot, str]:
        """Gather Native Accessibility Tree, Live Browser CDP DOM, and Local OCR concurrently."""
        async def _get_ax() -> UIElementSnapshot:
            if not self.config.enable_accessibility_tree:
                return UIElementSnapshot()
            return await asyncio.to_thread(
                capture_accessibility_snapshot,
                frame.monitor,
                is_android=(self.config.target_mode == TargetMode.ANDROID),
                android_serial=self.config.android_serial,
            )

        async def _get_dom() -> DOMSnapshot:
            if (
                not self.config.enable_browser_bridge
                or self.config.target_mode != TargetMode.DESKTOP
            ):
                return DOMSnapshot()
            return await self.browser_bridge.capture_dom_snapshot()

        ui_snap, dom_snap, ocr_str = await asyncio.gather(
            _get_ax(),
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
    ) -> str:
        """Look up the real OS Accessibility or Browser DOM label to defeat spoofed labels."""
        if isinstance(action, (ClickElementAction, TypeElementAction)):
            ui_el = ui_snap.get(action.element_id)
            if ui_el is not None:
                return ui_el.name
        elif isinstance(action, (BrowserClickAction, BrowserTypeAction)) and action.dom_id is not None:
            dom_el = dom_snap.get(action.dom_id)
            if dom_el is not None:
                return f"{dom_el.label} {dom_el.href}".strip()
        elif isinstance(
            action, (ClickAction, DoubleClickAction, RightClickAction, LongPressAction)
        ):
            hit = ui_snap.element_at(action.x, action.y)
            if hit is not None:
                return hit.name
        return ""

    async def _execute_plan(
        self,
        plan: AgentPlan,
        frame: ScreenFrame,
        ui_snap: UIElementSnapshot,
        dom_snap: DOMSnapshot,
        step: int,
        latency_ms: int,
    ) -> tuple[Optional[str], bool]:
        """Validate & execute a plan's actions. Returns (terminal_result, had_ui_effect)."""
        if plan.thought:
            self._emit(EventKind.THOUGHT, plan.thought, step=step, latency_ms=latency_ms)
        if plan.spoken_reply:
            self._emit(EventKind.SPOKEN, plan.spoken_reply, step=step, latency_ms=latency_ms)
            self.speaker.speak(plan.spoken_reply)

        if not plan.actions:
            summary = plan.spoken_reply or "No further actions."
            self._emit(EventKind.DONE, summary, step=step, state=AgentState.IDLE)
            return summary, False

        step_summaries: list[str] = []
        last_observation = ""
        performed_ui_mutation = False

        for action in plan.actions:
            if self._stop_event.is_set():
                break

            # Pre-validate element existence on semantic Accessibility actions
            if isinstance(action, (ClickElementAction, TypeElementAction)):
                if ui_snap.get(action.element_id) is None:
                    msg = (
                        f"Accessibility element #{action.element_id} not found; "
                        "check updated tree or use coordinates."
                    )
                    last_observation = msg
                    step_summaries.append(msg)
                    self._emit(EventKind.ERROR, msg, step=step)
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
                self._emit(EventKind.ERROR, msg, step=step)
                continue

            resolved_label = self._resolve_ground_truth_label(action, ui_snap, dom_snap)
            if (
                isinstance(action, (BrowserClickAction, BrowserTypeAction))
                and action.dom_id is None
                and action.selector
            ):
                resolved_label = await self.browser_bridge.describe_selector(action.selector)
            verdict = self.safety.evaluate(action, resolved_label=resolved_label)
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
                self._emit(EventKind.ERROR, verdict.reason, step=step)
                continue

            if verdict.level == RiskLevel.CONFIRM:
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

                self._emit(
                    EventKind.CONFIRM_REQUEST,
                    verdict.reason,
                    step=step,
                    state=AgentState.WAITING_CONFIRMATION,
                    **preview_meta,
                )
                approved = False
                if self.on_confirm is not None:
                    approved = await self.on_confirm(action, verdict.reason)
                self.audit.log(
                    "user_confirmation",
                    step=step,
                    action_type=action.type.value,
                    approved=approved,
                )
                if self._stop_event.is_set():
                    break
                self._emit(EventKind.STATE, "Continuing...", step=step, state=AgentState.RUNNING)
                if not approved:
                    last_observation = f"User declined action: {verdict.reason}"
                    step_summaries.append(last_observation)
                    continue
                # Reaching for the Allow button moved the mouse; that is not a takeover
                self.executor.reset_takeover()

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
                        msg = await self.browser_bridge.navigate(
                            action.url, launch_if_needed=action.launch_if_needed
                        )
                        # Check later actions in this plan against the new page's real labels
                        dom_snap = await self.browser_bridge.capture_dom_snapshot()
                        performed_ui_mutation = True
                    elif isinstance(action, BrowserClickAction):
                        msg = await self.browser_bridge.click_dom(
                            dom_id=action.dom_id, selector=action.selector
                        )
                        performed_ui_mutation = True
                    elif isinstance(action, BrowserTypeAction):
                        msg = await self.browser_bridge.type_dom(
                            text=action.text,
                            dom_id=action.dom_id,
                            selector=action.selector,
                            clear_before=action.clear_before,
                            press_enter=action.press_enter,
                        )
                        performed_ui_mutation = True
                    else:
                        page_text = await self.browser_bridge.read_page_text(action.max_chars)
                        last_observation = page_text[:1500]
                        msg = f"Read {len(page_text)} chars from active browser tab"

                    step_summaries.append(msg)
                    self.audit.log("browser_action_executed", step=step, action_type=action.type.value, message=msg)
                    self._emit(EventKind.ACTION, msg, step=step)
                except BrowserBridgeError as exc:
                    last_observation = f"Browser CDP error: {exc}"
                    step_summaries.append(last_observation)
                    self._emit(EventKind.ERROR, str(exc), step=step)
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
                    outcome = await asyncio.to_thread(
                        self.executor.execute, concrete, frame.monitor
                    )
                except UserTakeoverError as exc:
                    self.pause(str(exc))
                    await self._resume_event.wait()
                    break

                performed_ui_mutation = True
                step_summaries.append(outcome.message)
                self.audit.log("ax_click_executed", step=step, element_id=ui_el.elem_id, label=ui_el.name)
                self._emit(EventKind.ACTION, outcome.message, step=step)
                continue

            if isinstance(action, TypeElementAction):
                ui_el = ui_snap.get(action.element_id)
                assert ui_el is not None
                lbl = f"#{ui_el.elem_id} {ui_el.name}"
                try:
                    await asyncio.to_thread(
                        self.executor.execute,
                        ClickAction(x=ui_el.x, y=ui_el.y, label=lbl),
                        frame.monitor,
                    )
                    outcome = await asyncio.to_thread(
                        self.executor.execute,
                        TypeAction(
                            text=action.text,
                            press_enter=action.press_enter,
                            clear_before=action.clear_before,
                        ),
                        frame.monitor,
                    )
                except UserTakeoverError as exc:
                    self.pause(str(exc))
                    await self._resume_event.wait()
                    break

                performed_ui_mutation = True
                msg = f"Typed {len(action.text)} chars into element #{ui_el.elem_id} ({ui_el.name})"
                step_summaries.append(msg)
                self.audit.log("ax_type_executed", step=step, element_id=ui_el.elem_id, label=ui_el.name)
                self._emit(EventKind.ACTION, msg, step=step)
                continue

            # --- C. Async MCP Tool Execution ---
            if isinstance(action, CallMCPAction):
                try:
                    mcp_out = await self.mcp_manager.call(
                        action.server, action.tool, action.arguments
                    )
                    last_observation = mcp_out[:500]
                    msg = f"Called MCP {action.server}.{action.tool}"
                    step_summaries.append(msg)
                    self.audit.log("mcp_executed", step=step, server=action.server, tool=action.tool)
                    self._emit(EventKind.ACTION, msg, step=step)
                except MCPError as exc:
                    last_observation = f"MCP error: {exc}"
                    step_summaries.append(last_observation)
                    self._emit(EventKind.ERROR, str(exc), step=step)
                continue

            # --- D. Universal Vision / OS Input Execution ---
            try:
                outcome = await asyncio.to_thread(
                    self.executor.execute, action, frame.monitor
                )
            except UserTakeoverError as exc:
                self.pause(str(exc))
                await self._resume_event.wait()
                break

            if not isinstance(action, (WaitAction, AnnotateAction, ClearAnnotationsAction)):
                performed_ui_mutation = True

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
            self._emit(EventKind.ACTION, outcome.message, step=step)

            if outcome.needs_user_input or outcome.finished:
                self._record_step(step, plan, step_summaries, last_observation, latency_ms)

            if outcome.needs_user_input:
                self._pending_question = (self._current_goal, outcome.message)
                self._emit(
                    EventKind.ASK_USER,
                    outcome.message,
                    step=step,
                    state=AgentState.WAITING_USER,
                )
                return outcome.message, performed_ui_mutation

            if outcome.finished:
                self._emit(EventKind.DONE, outcome.message, step=step, state=AgentState.IDLE)
                return outcome.message, performed_ui_mutation

        self._record_step(step, plan, step_summaries, last_observation, latency_ms)
        return None, performed_ui_mutation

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
        self._emit(EventKind.STATE, f"Working on: {goal}", state=AgentState.RUNNING)

        mcp_tools_doc = await self._ensure_mcp_ready()
        final_summary = "Stopped before completion."
        prev_mutated = False
        invalid_plans = 0

        try:
            for step in range(1, self.config.max_steps_per_task + 1):
                if self._stop_event.is_set():
                    break
                await self._resume_event.wait()
                if self._stop_event.is_set():
                    break

                # 1. Observe screen + gather Accessibility Tree, Browser CDP DOM, & Local OCR
                frame = await asyncio.to_thread(self.screen.capture)
                ui_snap, dom_snap, grounding_context = await self._collect_semantic_grounding(frame)
                screen_unchanged = prev_mutated and (not frame.changed_from_previous)

                steering = list(self._steering_queue)
                self._steering_queue.clear()

                # 2. Plan next actions via configured multimodal provider
                t0 = time.monotonic()
                try:
                    plan = await self.provider.plan_step(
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
                except ValueError as exc:  # malformed JSON or an invalid action from the model
                    invalid_plans += 1
                    if invalid_plans >= 3:
                        raise
                    self._steering_queue[:0] = steering  # do not lose the user's redirection
                    note = f"Your previous reply was not a valid plan: {str(exc)[:300]}"
                    self._emit(EventKind.ERROR, note, step=step)
                    self.history.append(
                        StepHistoryItem(step=step, thought="", actions_summary=[note])
                    )
                    prev_mutated = False
                    continue
                invalid_plans = 0
                latency_ms = round((time.monotonic() - t0) * 1000)

                # 3. Validate safety (with ground-truth OS/DOM labels), log audit, and execute
                terminal_result, prev_mutated = await self._execute_plan(
                    plan, frame, ui_snap, dom_snap, step, latency_ms
                )
                if terminal_result is not None:
                    final_summary = terminal_result
                    return final_summary

                if self._stop_event.is_set():
                    break

                post_delay = self.config.speed_profile()["post_delay"]
                await asyncio.sleep(post_delay)
            else:
                final_summary = f"Reached max steps ({self.config.max_steps_per_task})."
                self._emit(EventKind.DONE, final_summary, state=AgentState.IDLE)

        except Exception as exc:
            final_summary = f"Error: {exc}"
            self.audit.log("session_error", error=str(exc))
            self._emit(EventKind.ERROR, str(exc), state=AgentState.IDLE)
            raise
        finally:
            self.audit.log("session_end", summary=final_summary)
            if self.state != AgentState.WAITING_USER:
                self.state = AgentState.IDLE

        return final_summary

    async def run_live(self, goal: str, live_model: str = "gemini-2.0-flash-live-001") -> str:
        """Run a full-duplex Gemini Live WebSocket computer-use session with semantic grounding."""
        goal = self._current_goal = await self._begin_run(goal)
        mcp_tools_doc = await self._ensure_mcp_ready()

        gemini_key = self.config.active_api_key(ProviderName.GEMINI)
        session = GeminiLiveSession(
            LiveSessionConfig(
                api_key=gemini_key,
                model=live_model,
                custom_instructions=self.config.custom_instructions,
                allow_shell=self.config.allow_shell_tool,
                mcp_tools_doc=mcp_tools_doc,
            )
        )
        self.audit.log("live_session_start", goal=goal, model=live_model)
        self._emit(EventKind.STATE, f"[Live] Connecting Gemini Live for: {goal}", state=AgentState.RUNNING)

        final_summary = "Live session stopped."
        prev_mutated = False
        try:
            await session.connect()
            for step in range(1, self.config.max_steps_per_task + 1):
                if self._stop_event.is_set():
                    break
                await self._resume_event.wait()
                if self._stop_event.is_set():
                    break

                frame = await asyncio.to_thread(self.screen.capture)
                ui_snap, dom_snap, grounding_context = await self._collect_semantic_grounding(frame)
                screen_unchanged = prev_mutated and (not frame.changed_from_previous)

                steering = list(self._steering_queue)
                self._steering_queue.clear()

                prompt = build_user_prompt(
                    goal=goal,
                    history=self.history,
                    steering_notes=steering,
                    monitor_width=frame.monitor.width,
                    monitor_height=frame.monitor.height,
                    ocr_context=grounding_context,
                    screen_unchanged=screen_unchanged,
                )

                t0 = time.monotonic()
                await session.send_screen_jpeg(frame.jpeg_bytes)
                await session.send_text(prompt)
                plan = await session.next_plan()
                latency_ms = round((time.monotonic() - t0) * 1000)

                if plan is None:
                    break

                terminal_result, prev_mutated = await self._execute_plan(
                    plan, frame, ui_snap, dom_snap, step, latency_ms
                )
                if terminal_result is not None:
                    final_summary = terminal_result
                    return final_summary

                if self._stop_event.is_set():
                    break
                await asyncio.sleep(self.config.speed_profile()["post_delay"])
            else:
                final_summary = f"Reached max steps ({self.config.max_steps_per_task})."
                self._emit(EventKind.DONE, final_summary, state=AgentState.IDLE)
        except Exception as exc:
            final_summary = f"Error: {exc}"
            self.audit.log("live_session_error", error=str(exc))
            self._emit(EventKind.ERROR, str(exc), state=AgentState.IDLE)
            raise
        finally:
            await session.close()
            self.audit.log("live_session_end", summary=final_summary)
            if self.state != AgentState.WAITING_USER:
                self.state = AgentState.IDLE

        return final_summary
