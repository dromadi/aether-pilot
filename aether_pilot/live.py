"""Drives a real-time session: the model watches, listens, speaks and acts at the same time."""

from __future__ import annotations

import asyncio
import base64
import time
from collections.abc import Callable
from typing import Any, Optional

from aether_pilot.accessibility import UIElementSnapshot
from aether_pilot.actions import ActionType, AgentPlan
from aether_pilot.agent import AetherAgent, AgentState, EventKind
from aether_pilot.browser_bridge import DOMSnapshot
from aether_pilot.providers.gemini_live import (
    COMPUTER_TOOL,
    DONE_TOOL,
    INSPECT_TOOL,
    GeminiLiveSession,
    LiveConnectionLost,
    parse_live_actions,
)
from aether_pilot.screen import Glance, ScreenFrame
from aether_pilot.voice import LiveAudio, VoiceError

AudioFactory = Callable[[Callable[[bytes], None]], LiveAudio]


class LiveRunner:
    """Runs one live session on top of an agent's screen, safety checks and executor."""

    FRAME_INTERVAL = 1.0  # the API accepts at most one frame per second
    WATCH_INTERVAL = 0.1  # how often to check whether the screen changed
    KEEPALIVE_SECONDS = 20.0  # resend an unchanged screen: the API drops silent sessions
    IDLE_SECONDS = 45.0  # with a goal, how long the model may do nothing before a reminder
    MAX_RECONNECTS = 3

    def __init__(
        self,
        agent: AetherAgent,
        session: GeminiLiveSession,
        goal: str = "",
        audio_factory: Optional[AudioFactory] = None,
    ) -> None:
        self.agent = agent
        self.session = session
        self.goal = goal
        self._audio_factory = audio_factory
        self.audio: Optional[LiveAudio] = None
        self.mic_muted = False

        self._loop = asyncio.get_running_loop()
        self._audio_queue: asyncio.Queue[bytes] = asyncio.Queue(maxsize=100)  # 5 s
        self._calls: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._cancelled: set[str] = set()
        self._active_call = ""
        self._capture_lock = asyncio.Lock()
        self._frame_lock = asyncio.Lock()
        self._sent_frame = ""
        self._sent_glance: Optional[Glance] = None
        self._sent_at = 0.0
        self._ui = UIElementSnapshot()
        self._dom = DOMSnapshot()
        self._heard = ""
        self._reply = ""
        self._step = 0
        self._steps_since_user = 0
        self._user_spoke = True
        self._reminders = 0
        self._last_activity = time.monotonic()
        self._result: Optional[str] = None

    # --- Session lifecycle --------------------------------------------------

    async def run(self) -> str:
        self._start_audio()
        reconnects = 0
        started = False
        try:
            while True:
                connected_at = time.monotonic()
                try:
                    await self.agent.unless_interrupted(self.session.connect())
                    if self.agent.stop_requested:
                        return "Live session stopped."
                    if self.agent.interrupted:  # typed text arrived; it is sent once connected
                        self.agent.clear_interrupt()
                        continue
                    await self._greet(resumed=started)
                    started = True
                    await self._run_connection()
                    return self._result or "Live session ended."
                except LiveConnectionLost as exc:
                    if time.monotonic() - connected_at > 60:
                        reconnects = 0  # it worked for a while, so this is a new problem
                    reconnects += 1
                    if not exc.retryable or reconnects > self.MAX_RECONNECTS:
                        raise
                    self.agent.audit.log("live_reconnect", reason=str(exc))
                    self._status("Connection lost, reconnecting...")
                    await self.agent.unless_interrupted(asyncio.sleep(2 ** (reconnects - 1)))
                    if self.agent.stop_requested:
                        return self._result or "Live session ended."
        finally:
            await self.session.close()
            if self.audio is not None:
                await asyncio.to_thread(self.audio.close)

    def _start_audio(self) -> None:
        if self._audio_factory is None:
            return

        def _from_audio_thread(chunk: bytes) -> None:
            try:
                self._loop.call_soon_threadsafe(self._queue_audio, chunk)
            except RuntimeError:
                pass  # loop already closed

        audio = self._audio_factory(_from_audio_thread)
        try:
            audio.start()
            self.audio = audio
        except VoiceError as exc:
            self._status(f"{exc} Continuing with text only.")

    def _queue_audio(self, chunk: bytes) -> None:
        if self._audio_queue.full():
            self._audio_queue.get_nowait()  # on a slow connection, prefer recent speech
        self._audio_queue.put_nowait(chunk)

    async def _greet(self, resumed: bool) -> None:
        # Calls and frames of an earlier connection mean nothing to this one
        self._calls = asyncio.Queue()
        self._cancelled.clear()
        self._active_call = ""
        self._sent_frame = ""
        self._last_activity = time.monotonic()
        await self._send_frame()
        if resumed:
            text = "The connection was briefly lost. Look at the screen, then continue where you were."
            if self.goal or not self.session.resume_handle:
                await self.session.send_text(text)
        elif self.goal:
            await self.session.send_text(self.goal)
        if self.audio is not None:
            self._status(
                "Live: listening. Just talk, also while I am speaking."
                if self.audio.can_interrupt
                else "Live: listening. Just talk."
            )
        else:
            self._status("Live: connected.")

    async def _run_connection(self) -> None:
        """Run all streams until one of them ends the session or the connection drops."""
        tasks = [
            asyncio.create_task(job())
            for job in (
                self._receive,
                self._work,
                self._stream_screen,
                self._stream_audio,
                self._forward_typed_text,
                self._supervise,
            )
        ]
        try:
            done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        finally:
            if self._active_call:
                await self.agent.abandon(tasks[1])
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
        for task in done:
            task.result()  # re-raise the failure that ended the session

    async def _supervise(self) -> None:
        """Ends the session on Stop, keeps the microphone in step with the agent's state."""
        while not self.agent.stop_requested:
            if self.audio is not None:
                # While waiting for Allow/Deny, room noise must not cancel the pending action,
                # and a spoken "yes" (possibly from a video) must not approve it.
                self.audio.muted = self.mic_muted or self.agent.state in (
                    AgentState.PAUSED,
                    AgentState.WAITING_CONFIRMATION,
                )
            if self.goal and self._busy:
                self._last_activity = time.monotonic()
            elif self.goal and time.monotonic() - self._last_activity > self.IDLE_SECONDS:
                if await self._remind():
                    return
            await asyncio.sleep(0.05)
        self._result = "Live session stopped."

    @property
    def _busy(self) -> bool:
        return bool(self._active_call) or not self._calls.empty()

    async def _remind(self) -> bool:
        """The model went quiet before calling task_done. Returns True to give up."""
        self._last_activity = time.monotonic()
        self._reminders += 1
        if self._reminders > 2:
            self._result = "The model stopped before confirming that the goal was achieved."
            self.agent.emit(EventKind.ERROR, self._result)
            return True
        await self.session.send_text(
            "If the goal is achieved, call task_done. Otherwise continue working on it."
        )
        return False

    # --- Sending ------------------------------------------------------------

    async def _capture(self) -> ScreenFrame:
        async with self._capture_lock:
            return await asyncio.to_thread(self.agent.screen.capture)

    async def _send_frame(self) -> ScreenFrame:
        """Show the model the screen as it is now, respecting the API's frame rate."""
        async with self._frame_lock:
            # Wait first and look afterwards, so what we send is never old
            await asyncio.sleep(self._sent_at + self.FRAME_INTERVAL - time.monotonic())
            frame = await self._capture()
            silent_for = time.monotonic() - self._sent_at
            if frame.sha256 != self._sent_frame or silent_for >= self.KEEPALIVE_SECONDS:
                self._sent_frame, self._sent_glance = frame.sha256, frame.glance
                self._sent_at = time.monotonic()
                await self.session.send_screen_jpeg(frame.jpeg_bytes)
            return frame

    async def _stream_screen(self) -> None:
        """Send a frame as soon as the screen changes.

        Changes too small to notice in a glance are found by the full look every second.
        """
        looked_at = time.monotonic()
        while True:
            started = time.monotonic()
            glance = await self.agent.peek() if self._idle_screen else None
            took = time.monotonic() - started
            changed = (
                glance is not None
                and self._sent_glance is not None
                and glance.differs_from(self._sent_glance)
            )
            due = time.monotonic() - looked_at >= self.FRAME_INTERVAL
            if self._idle_screen and (changed or due):
                await self._send_frame()
                looked_at = time.monotonic()
            await asyncio.sleep(max(self.WATCH_INTERVAL, took * 4))  # stay light on slow machines

    @property
    def _idle_screen(self) -> bool:
        """The agent is not acting itself; after an action it shows the result anyway."""
        return not self._active_call and self.agent.is_running

    async def _stream_audio(self) -> None:
        while True:
            await self.session.send_audio(await self._audio_queue.get())

    async def _forward_typed_text(self) -> None:
        while True:
            for text in self.agent.take_steering():
                self._on_user_input()
                if self.audio is not None:
                    self.audio.clear()
                await self.session.send_text(text)
            await asyncio.sleep(0.05)

    # --- Receiving ----------------------------------------------------------

    def _on_user_input(self) -> None:
        self._steps_since_user = 0
        self._reminders = 0
        self._user_spoke = True

    async def _receive(self) -> None:
        async for message in self.session.events():
            self._last_activity = time.monotonic()
            for call in (message.get("toolCall") or {}).get("functionCalls") or []:
                self._flush_transcripts()
                self._calls.put_nowait(call)

            cancelled = (message.get("toolCallCancellation") or {}).get("ids") or []
            if cancelled:
                self._cancelled.update(cancelled)
                if self._active_call in cancelled:
                    self.agent.interrupt()

            content = message.get("serverContent")
            if content and await self._on_content(content):
                return

    async def _on_content(self, content: dict[str, Any]) -> bool:
        heard = (content.get("inputTranscription") or {}).get("text")
        if heard:
            self._heard += heard
            self._on_user_input()
        if content.get("interrupted") and self.audio is not None:
            self.audio.clear()
        for part in (content.get("modelTurn") or {}).get("parts") or []:
            data = (part.get("inlineData") or {}).get("data")
            if data and self.audio is not None:
                self.audio.play(base64.b64decode(data))
        self._reply += (content.get("outputTranscription") or {}).get("text") or ""
        if content.get("interrupted") or content.get("turnComplete"):
            self._flush_transcripts()
        if content.get("turnComplete") and not content.get("interrupted"):
            if self.goal and not self._busy:
                return await self._remind()
        return False

    def _flush_transcripts(self) -> None:
        heard, self._heard = self._heard.strip(), ""
        reply, self._reply = self._reply.strip(), ""
        if heard:
            self._status(f'You said: "{heard}"')
        if reply:
            self.agent.emit(EventKind.SPOKEN, reply)
            if self.audio is None:
                self.agent.speaker.speak(reply)

    def _status(self, message: str) -> None:
        self.agent.emit(EventKind.STATE, message)

    # --- Acting -------------------------------------------------------------

    async def _work(self) -> None:
        """Run function calls one at a time so receiving never blocks on them."""
        while True:
            call = await self._calls.get()
            call_id, name = str(call.get("id") or ""), str(call.get("name") or "")
            if call_id in self._cancelled:
                continue
            self._active_call = call_id or "call"
            self._reminders = 0
            self.agent.clear_interrupt()
            try:
                response = await self._handle(name, call.get("args") or {})
                if self._result is not None:
                    return
                if call_id not in self._cancelled:
                    await self.session.send_tool_result(call_id, name, response)
            finally:
                self._active_call = ""

    async def _handle(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        agent = self.agent
        if name == DONE_TOOL:
            self._result = str(args.get("summary") or "Task completed.")
            agent.emit(EventKind.DONE, self._result, step=self._step, state=AgentState.IDLE)
            return {}
        await agent.wait_until_resumed()
        if name == INSPECT_TOOL:
            return await self._observe({})
        if name != COMPUTER_TOOL:
            return {"error": f"Unknown function: {name}"}

        limit = agent.config.max_steps_per_task
        if self._steps_since_user >= limit:
            message = f"Reached max steps ({limit})."
            if self.goal:
                self._result = message
                agent.emit(EventKind.DONE, message, state=AgentState.IDLE)
            return {"error": f"{message} Stop and ask the user how to continue."}
        self._step += 1
        self._steps_since_user += 1

        try:
            plan = AgentPlan(actions=parse_live_actions(args))
        except ValueError as exc:
            return {"error": f"Invalid actions: {str(exc)[:300]}"}
        if not self.goal and any(a.type in (ActionType.ASK_USER, ActionType.DONE) for a in plan.actions):
            # Both end a task, and here they would hang up on the user
            return {"error": "This is a conversation. Say it to the user instead."}

        if self._user_spoke:
            # Between requests the mouse is the user's; moving it is not a takeover
            agent.executor.reset_takeover()
            self._user_spoke = False
        latency_ms = round((time.monotonic() - self._sent_at) * 1000)
        frame = await self._capture()
        terminal, _ = await agent.execute_plan(
            plan, frame, self._ui, self._dom, self._step, max(0, latency_ms), live=True
        )
        if terminal is not None:
            self._result = terminal
            return {}
        done = agent.history[-1]
        result = {"result": "; ".join(done.actions_summary)}
        if done.observation:
            result["output"] = done.observation
        await agent.settle()
        return await self._observe(result)

    async def _observe(self, result: dict[str, Any]) -> dict[str, Any]:
        """Show the model the screen as it is now and list its elements."""
        frame = await self._send_frame()
        self._ui, self._dom, elements = await self.agent.collect_semantic_grounding(frame)
        result["screen_elements"] = elements or "No element list available; use coordinates."
        return result
