"""Core real-time computer-use agent loop for Aether Pilot.

Features:
- Continuous observe -> OCR ground -> plan -> safety-check -> audit -> act loop
- Full-duplex Gemini Live WebSocket session execution (`run_live`)
- Desktop (Windows/macOS/Linux) AND Android ADB pilot modes
- External MCP (Model Context Protocol) tool calling with clean teardown
- Jarvis TTS spoken replies with instant barge-in cancellation
- Perceptual dHash stuck-screen detection
- Human-in-the-loop confirmation & strict Click Approval with overlay target preview
- Automatic pause on mouse takeover & instant stop on double-Esc
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from aether_pilot.actions import (
    AgentPlan,
    AnnotateAction,
    CallMCPAction,
    ClearAnnotationsAction,
    ClickAction,
    DoubleClickAction,
    DragAction,
    LongPressAction,
    PilotAction,
    RightClickAction,
    WaitAction,
)
from aether_pilot.android import AndroidInputBackend, AndroidScreenCapture
from aether_pilot.audit_log import AuditLogger, redact_secrets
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
    """Orchestrates screen vision, OCR, multi-provider AI, MCP, TTS, audit, and execution."""

    def __init__(
        self,
        config: AetherConfig,
        provider: Optional[BaseProvider] = None,
        screen: Optional[ScreenCapture] = None,
        executor: Optional[ActionExecutor] = None,
        mcp_manager: Optional[MCPManager] = None,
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

        self.config = config
        if self._provider is not None:
            try:
                loop = asyncio.get_running_loop()
                loop.create_task(self._provider.aclose())
            except RuntimeError:
                pass
        self._provider = None

        self.screen = self._build_screen(config)
        self.executor.config = config
        if config.target_mode == TargetMode.ANDROID:
            if prev_target != TargetMode.ANDROID or prev_serial != config.android_serial:
                self.executor.set_backend(AndroidInputBackend(serial=config.android_serial))
        elif prev_target == TargetMode.ANDROID:
            # Restore lazy desktop PyAutoGUIBackend when switching back from Android
            self.executor.set_backend(None)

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
            self.mcp_manager = MCPManager(config.mcp_servers)
            self._mcp_started = False

    @property
    def provider(self) -> BaseProvider:
        if self._provider is None:
            self._provider = create_provider(self.config)
        return self._provider

    async def close(self) -> None:
        """Cleanly release HTTP clients, TTS child process, and stdio MCP servers."""
        self.speaker.stop()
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
            self.speaker.stop()  # Barge-in: interrupt ongoing speech immediately
            self._steering_queue.append(text)
            self.audit.log("user_steer", instruction=text)
            self._emit(EventKind.SPOKEN, f"Redirected: {text}")
            if self.state == AgentState.PAUSED:
                self.resume()

    def pause(self, reason: str = "Paused by user.") -> None:
        self.speaker.stop()
        self._resume_event.clear()
        self.audit.log("agent_paused", reason=reason)
        self._emit(EventKind.STATE, reason, state=AgentState.PAUSED)

    def resume(self) -> None:
        self.executor.reset_takeover()
        self._resume_event.set()
        self.audit.log("agent_resumed")
        self._emit(EventKind.STATE, "Resuming...", state=AgentState.RUNNING)

    def stop(self, reason: str = "Stopped.") -> None:
        self.speaker.stop()
        self._stop_event.set()
        self._resume_event.set()
        self.audit.log("agent_stopped", reason=reason)
        self._emit(EventKind.STATE, reason, state=AgentState.IDLE)

    def clear_memory(self) -> None:
        self.history.clear()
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

    async def _execute_plan(
        self,
        plan: AgentPlan,
        frame: ScreenFrame,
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

            verdict = self.safety.evaluate(action)
            self.audit.log(
                "action_evaluated",
                step=step,
                action_type=action.type.value,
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

            # Async MCP tool invocation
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

            if outcome.needs_user_input:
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

        self.history.append(
            StepHistoryItem(
                step=step,
                thought=plan.thought,
                actions_summary=step_summaries,
                observation=last_observation,
                latency_ms=latency_ms,
            )
        )
        return None, performed_ui_mutation

    async def run(self, goal: str) -> str:
        """Run the observe-plan-act loop until done, stopped, or max steps reached."""
        self._stop_event.clear()
        self._resume_event.set()
        self.executor.reset_takeover()
        self.audit.log(
            "session_start",
            goal=goal,
            provider=self.config.provider.value,
            model=self.config.model,
            target_mode=self.config.target_mode.value,
        )
        self._emit(EventKind.STATE, f"Working on: {goal}", state=AgentState.RUNNING)

        mcp_tools_doc = await self._ensure_mcp_ready()
        final_summary = "Stopped before completion."
        prev_mutated = False

        try:
            for step in range(1, self.config.max_steps_per_task + 1):
                if self._stop_event.is_set():
                    break
                await self._resume_event.wait()
                if self._stop_event.is_set():
                    break

                # 1. Observe current screen + optional local OCR anchors
                frame = await asyncio.to_thread(self.screen.capture)
                ocr_context = await self._extract_ocr_prompt(frame)
                screen_unchanged = prev_mutated and (not frame.changed_from_previous)

                steering = list(self._steering_queue)
                self._steering_queue.clear()

                # 2. Plan next actions via configured multimodal provider
                t0 = time.monotonic()
                plan = await self.provider.plan_step(
                    goal=goal,
                    frame=frame,
                    history=self.history,
                    steering_notes=steering,
                    custom_instructions=self.config.custom_instructions,
                    allow_shell=self.config.allow_shell_tool,
                    mcp_tools_doc=mcp_tools_doc,
                    ocr_context=ocr_context,
                    screen_unchanged=screen_unchanged,
                )
                latency_ms = round((time.monotonic() - t0) * 1000)

                # 3. Validate safety, log audit, and execute
                terminal_result, prev_mutated = await self._execute_plan(
                    plan, frame, step, latency_ms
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
        """Run a full-duplex Gemini Live WebSocket computer-use session."""
        self._stop_event.clear()
        self._resume_event.set()
        self.executor.reset_takeover()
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
                ocr_context = await self._extract_ocr_prompt(frame)
                screen_unchanged = prev_mutated and (not frame.changed_from_previous)

                steering = list(self._steering_queue)
                self._steering_queue.clear()

                prompt = build_user_prompt(
                    goal=goal,
                    history=self.history,
                    steering_notes=steering,
                    monitor_width=frame.monitor.width,
                    monitor_height=frame.monitor.height,
                    ocr_context=ocr_context,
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
                    plan, frame, step, latency_ms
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
