"""Core real-time computer-use agent loop for Aether Pilot.

Features:
- Continuous observe -> plan -> safety-check -> act loop
- Desktop (Windows/macOS/Linux) AND Android ADB pilot modes
- External MCP (Model Context Protocol) tool calling
- Live mid-task steering (redirect the agent while it is working)
- Human-in-the-loop confirmation & strict Click Approval with overlay target preview
- Automatic pause on mouse takeover & instant stop on double-Esc
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import Awaitable, Callable, Optional

from aether_pilot.actions import (
    CallMCPAction,
    ClickAction,
    DoubleClickAction,
    DragAction,
    PilotAction,
    RightClickAction,
)
from aether_pilot.android import AndroidInputBackend, AndroidScreenCapture
from aether_pilot.config import AetherConfig, TargetMode
from aether_pilot.executor import ActionExecutor, UserTakeoverError
from aether_pilot.mcp_client import MCPError, MCPManager
from aether_pilot.providers import BaseProvider, StepHistoryItem, create_provider
from aether_pilot.safety import RiskLevel, SafetyPolicy
from aether_pilot.screen import ScreenCapture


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
    """Orchestrates screen vision, multi-provider AI planning, MCP, safety, and execution."""

    def __init__(
        self,
        config: AetherConfig,
        provider: Optional[BaseProvider] = None,
        screen: Optional[ScreenCapture] = None,
        executor: Optional[ActionExecutor] = None,
        mcp_manager: Optional[MCPManager] = None,
        on_event: Optional[EventCallback] = None,
        on_confirm: Optional[ConfirmCallback] = None,
    ) -> None:
        self.config = config
        self._provider = provider
        self.screen = screen or self._build_screen(config)
        self.executor = executor or self._build_executor(config)
        self.mcp_manager = mcp_manager or MCPManager(config.mcp_servers)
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
        self.config = config
        self._provider = None
        self.screen = self._build_screen(config)
        self.executor.config = config
        if config.target_mode == TargetMode.ANDROID:
            self.executor._backend = AndroidInputBackend(serial=config.android_serial)
        self.executor.takeover.threshold_px = config.mouse_takeover_threshold_px
        self.safety = SafetyPolicy(
            confirm_risky_actions=config.confirm_risky_actions,
            allow_shell_tool=config.allow_shell_tool,
            click_approval_mode=config.click_approval_mode,
        )

    @property
    def provider(self) -> BaseProvider:
        if self._provider is None:
            self._provider = create_provider(self.config)
        return self._provider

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
        if self.on_event:
            self.on_event(
                AgentEvent(
                    kind=kind,
                    message=message,
                    step=step,
                    state=self.state,
                    metadata=metadata,
                )
            )

    def steer(self, instruction: str) -> None:
        """Inject a live mid-task redirection from voice or text."""
        text = instruction.strip()
        if text:
            self._steering_queue.append(text)
            self._emit(EventKind.SPOKEN, f"Redirected: {text}")
            if self.state == AgentState.PAUSED:
                self.resume()

    def pause(self, reason: str = "Paused by user.") -> None:
        self._resume_event.clear()
        self._emit(EventKind.STATE, reason, state=AgentState.PAUSED)

    def resume(self) -> None:
        self.executor.reset_takeover()
        self._resume_event.set()
        self._emit(EventKind.STATE, "Resuming...", state=AgentState.RUNNING)

    def stop(self, reason: str = "Stopped.") -> None:
        self._stop_event.set()
        self._resume_event.set()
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

    async def run(self, goal: str) -> str:
        """Run the observe-plan-act loop until done, stopped, or max steps reached."""
        self._stop_event.clear()
        self._resume_event.set()
        self.executor.reset_takeover()
        self._emit(EventKind.STATE, f"Working on: {goal}", state=AgentState.RUNNING)

        mcp_tools_doc = await self._ensure_mcp_ready()
        final_summary = "Stopped before completion."

        try:
            for step in range(1, self.config.max_steps_per_task + 1):
                if self._stop_event.is_set():
                    break

                await self._resume_event.wait()
                if self._stop_event.is_set():
                    break

                # 1. Observe current screen (Desktop or Android ADB)
                frame = await asyncio.to_thread(self.screen.capture)

                # Consume any live steering instructions
                steering = list(self._steering_queue)
                self._steering_queue.clear()

                # 2. Ask configured AI provider for next actions
                plan = await self.provider.plan_step(
                    goal=goal,
                    frame=frame,
                    history=self.history,
                    steering_notes=steering,
                    custom_instructions=self.config.custom_instructions,
                    allow_shell=self.config.allow_shell_tool,
                    mcp_tools_doc=mcp_tools_doc,
                )

                if plan.thought:
                    self._emit(EventKind.THOUGHT, plan.thought, step=step)
                if plan.spoken_reply:
                    self._emit(EventKind.SPOKEN, plan.spoken_reply, step=step)

                if not plan.actions:
                    final_summary = plan.spoken_reply or "No further actions."
                    self._emit(EventKind.DONE, final_summary, step=step, state=AgentState.IDLE)
                    return final_summary

                step_summaries: list[str] = []
                last_observation = ""

                # 3. Validate safety & execute actions sequentially
                for action in plan.actions:
                    if self._stop_event.is_set():
                        break

                    verdict = self.safety.evaluate(action)
                    if verdict.level == RiskLevel.BLOCKED:
                        last_observation = f"BLOCKED: {verdict.reason}"
                        step_summaries.append(last_observation)
                        self._emit(EventKind.ERROR, verdict.reason, step=step)
                        continue

                    if verdict.level == RiskLevel.CONFIRM:
                        preview_meta = {}
                        if isinstance(action, (ClickAction, DoubleClickAction, RightClickAction)):
                            px, py = frame.monitor.norm_to_pixel(action.x, action.y)
                            preview_meta = {"preview_x": px, "preview_y": py, "preview_label": action.label}
                        elif isinstance(action, DragAction):
                            px, py = frame.monitor.norm_to_pixel(action.start_x, action.start_y)
                            preview_meta = {"preview_x": px, "preview_y": py, "preview_label": action.label}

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
                        self._emit(EventKind.STATE, "Continuing...", step=step, state=AgentState.RUNNING)
                        if not approved:
                            last_observation = f"User declined action: {verdict.reason}"
                            step_summaries.append(last_observation)
                            continue

                    # Handle async MCP tool call directly
                    if isinstance(action, CallMCPAction):
                        try:
                            mcp_out = await self.mcp_manager.call(
                                action.server, action.tool, action.arguments
                            )
                            last_observation = mcp_out[:500]
                            msg = f"Called MCP {action.server}.{action.tool}"
                            step_summaries.append(msg)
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

                    step_summaries.append(outcome.message)
                    if outcome.shell_output:
                        last_observation = outcome.shell_output[:500]
                    self._emit(EventKind.ACTION, outcome.message, step=step)

                    if outcome.needs_user_input:
                        self._emit(
                            EventKind.ASK_USER,
                            outcome.message,
                            step=step,
                            state=AgentState.WAITING_USER,
                        )
                        return outcome.message

                    if outcome.finished:
                        final_summary = outcome.message
                        self._emit(EventKind.DONE, final_summary, step=step, state=AgentState.IDLE)
                        return final_summary

                self.history.append(
                    StepHistoryItem(
                        step=step,
                        thought=plan.thought,
                        actions_summary=step_summaries,
                        observation=last_observation,
                    )
                )

                post_delay = self.config.speed_profile()["post_delay"]
                await asyncio.sleep(post_delay)

            else:
                final_summary = f"Reached max steps ({self.config.max_steps_per_task})."
                self._emit(EventKind.DONE, final_summary, state=AgentState.IDLE)

        except Exception as exc:
            final_summary = f"Error: {exc}"
            self._emit(EventKind.ERROR, str(exc), state=AgentState.IDLE)
            raise
        finally:
            if self.state != AgentState.WAITING_USER:
                self.state = AgentState.IDLE

        return final_summary
