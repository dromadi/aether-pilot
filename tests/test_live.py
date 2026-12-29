"""Live sessions, interruption, voice capture and stale-target protection."""

from __future__ import annotations

import asyncio
import base64
import json
import math
import random
import sys
import time
from array import array
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
import websockets
from PIL import Image

from aether_pilot import accessibility, voice
from aether_pilot.accessibility import UIElement, UIElementSnapshot, _JsonLineHelper
from aether_pilot.actions import AgentPlan, PilotAction, parse_action
from aether_pilot.agent import AetherAgent, AgentState, EventKind
from aether_pilot.config import ActionSpeed, AetherConfig
from aether_pilot.executor import ActionExecutor, ExecutionOutcome
from aether_pilot.focus import FocusedWindow
from aether_pilot.live import LiveRunner
from aether_pilot.providers import AnthropicProvider, OpenAIProvider
from aether_pilot.providers import gemini_live as gl
from aether_pilot.screen import MonitorBounds, ScreenCapture

BOUNDS = MonitorBounds(0, 0, 1000, 1000)


class FakeScreen(ScreenCapture):
    shade = 0

    def capture(self):
        return self.encode_image(Image.new("RGB", (64, 64), (self.shade,) * 3), BOUNDS)


class FakeExecutor:
    """Records actions; `on_execute` lets a test change the world in between."""

    def __init__(self):
        self.done, self.on_execute = [], None
        self.takeover = SimpleNamespace(threshold_px=0)

    def reset_takeover(self):
        pass

    def execute(self, action, _monitor):
        if action.type.value == "wait":
            time.sleep(action.seconds)
        self.done.append(action)
        if self.on_execute:
            self.on_execute(action)
        kind = action.type.value
        return ExecutionOutcome(
            True,
            getattr(action, "summary", "") or getattr(action, "question", "") or kind,
            finished=kind == "done",
            needs_user_input=kind == "ask_user",
        )


def make_agent(provider=None, **kwargs):
    events = []
    cfg = AetherConfig(
        gemini_api_key="secret-key-123456",
        enable_browser_bridge=False,
        enable_ocr_context=False,
        enable_audit_log=False,
        action_speed=ActionSpeed.FAST,
        enable_accessibility_tree=kwargs.pop("ax", False),
    )
    agent = AetherAgent(
        cfg, provider=provider, screen=FakeScreen(), executor=FakeExecutor(), on_event=events.append, **kwargs
    )
    agent.events = events
    return agent


def snap(*names, at=((500, 500),)):
    points = list(at) + [(100 * i, 100) for i in range(1, 10)]
    return UIElementSnapshot(
        source="test",
        elements=[
            UIElement(elem_id=i + 1, role="button", name=n, x=points[i][0], y=points[i][1], width=50, height=50)
            for i, n in enumerate(names)
        ],
    )


# --- A strict stand-in for the Gemini Live server ---------------------------


class FakeGemini:
    """Accepts only messages the documented protocol allows, then plays a script."""

    def __init__(self, *scripts):
        self.scripts = list(scripts)
        self.setups, self.texts, self.results, self.frames, self.audio = [], [], {}, [], []
        self.problems = []
        self.changed = asyncio.Event()

    async def __aenter__(self):
        self.server = await websockets.serve(self._serve, "127.0.0.1", 0, max_size=None)
        return self

    async def __aexit__(self, *_):
        self.server.close()

    @property
    def host(self):
        return f"ws://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def _serve(self, ws):
        if "key" in ws.request.path or not ws.request.headers.get("x-goog-api-key"):
            self.problems.append("the key belongs in a header, not in the address")
        setup = json.loads(await ws.recv())["setup"]
        self.setups.append(setup)
        if setup["generationConfig"]["responseModalities"] != ["AUDIO"]:
            await ws.close(1007, "only AUDIO is supported")
            return
        self.ws = ws
        # The real server sends JSON in binary frames
        await ws.send(json.dumps({"setupComplete": {}}).encode())
        reader = asyncio.create_task(self._read(ws))
        try:
            await self.scripts.pop(0)(self)
        except websockets.ConnectionClosed:
            pass
        except Exception as exc:
            self.problems.append(repr(exc))
        finally:
            reader.cancel()

    async def _read(self, ws):
        async for raw in ws:
            msg = json.loads(raw)
            (kind, body), = msg.items()
            if kind == "realtimeInput":
                (field, value), = body.items()
                if field == "video" and value["mimeType"] == "image/jpeg":
                    self.frames.append((time.monotonic(), base64.b64decode(value["data"])))
                elif field == "audio" and value["mimeType"] == "audio/pcm;rate=16000":
                    self.audio.append(base64.b64decode(value["data"]))
                elif field == "text" and isinstance(value, str):
                    self.texts.append(value)
                else:
                    self.problems.append(f"bad realtimeInput {field}")
            elif kind == "toolResponse":
                for item in body["functionResponses"]:
                    assert set(item) == {"id", "name", "response"} and isinstance(item["response"], dict)
                    self.results[item["id"]] = item["response"]
            else:
                self.problems.append(f"unexpected message {kind}")
            self.changed.set()

    async def until(self, condition, timeout=5.0):
        async def _wait():
            while not condition():
                self.changed.clear()
                try:
                    await asyncio.wait_for(self.changed.wait(), 0.05)
                except asyncio.TimeoutError:
                    pass

        await asyncio.wait_for(_wait(), timeout)

    async def send(self, **message):
        await self.ws.send(json.dumps(message).encode())

    async def call(self, call_id, name, **args):
        await self.send(toolCall={"functionCalls": [{"id": call_id, "name": name, "args": args}]})

    async def computer(self, call_id, *actions):
        await self.call(call_id, "computer", actions=list(actions))

    async def result(self, call_id):
        await self.until(lambda: call_id in self.results)
        return self.results[call_id]


@pytest.fixture
def live(monkeypatch):
    monkeypatch.setattr(LiveRunner, "FRAME_INTERVAL", 0.05)

    async def _run(agent, gemini, goal="", audio_factory=None):
        monkeypatch.setattr(gl.LiveSessionConfig, "ws_host", gemini.host)
        original = gl.LiveSessionConfig.__init__

        def _init(self, *a, **k):
            original(self, *a, **{**k, "ws_host": gemini.host})

        monkeypatch.setattr(gl.LiveSessionConfig, "__init__", _init)
        result = await asyncio.wait_for(agent.run_live(goal, audio_factory=audio_factory), 15)
        assert gemini.problems == []
        return result

    return _run


async def test_live_goal_runs_tools_and_finishes(live):
    async def script(g):
        await g.until(lambda: g.texts and g.frames)
        await g.computer("1", {"type": "click", "x": 10, "y": 20, "label": "Open"}, {"type": "type", "text": "hi"})
        assert "click" in (await g.result("1"))["result"]
        await g.computer("2", {"type": "teleport"})
        assert "Invalid actions" in (await g.result("2"))["error"]
        await g.call("3", "inspect_screen")
        assert "screen_elements" in await g.result("3")
        await g.call("4", "task_done", summary="Beres")
        await asyncio.sleep(5)

    agent = make_agent()
    async with FakeGemini(script) as g:
        assert await live(agent, g, goal="Buka file") == "Beres"
        assert g.texts == ["Buka file"]
        assert g.setups[0]["contextWindowCompression"] == {"slidingWindow": {}}
        assert g.setups[0]["generationConfig"]["speechConfig"] == {"languageCode": "id-ID"}
    assert [a.type.value for a in agent.executor.done] == ["click", "type"]
    assert agent.state == AgentState.IDLE and agent.live is None


async def test_live_speech_cancels_running_actions(live):
    async def script(g):
        await g.computer("1", {"type": "wait", "seconds": 2}, {"type": "click", "x": 1, "y": 1, "label": "Next"})
        await asyncio.sleep(0.2)
        await g.send(
            serverContent={"interrupted": True, "inputTranscription": {"text": "tunggu, jangan"}},
            toolCallCancellation={"ids": ["1"]},
        )
        await g.computer("2", {"type": "press_key", "key": "tab"})
        await g.result("2")
        agent.stop()
        await asyncio.sleep(5)

    agent = make_agent()
    async with FakeGemini(script) as g:
        started = time.monotonic()
        await live(agent, g)
        assert time.monotonic() - started < 1.8
        assert "1" not in g.results  # a cancelled call must not be answered
    assert [a.type.value for a in agent.executor.done] == ["press_key"]
    assert any("tunggu, jangan" in e.message for e in agent.events)


async def test_live_risky_action_waits_for_allow_and_cannot_be_approved_late(live):
    asked = asyncio.Event()

    async def never_answers(_action, _reason):
        asked.set()
        await asyncio.sleep(30)
        return True

    async def script(g):
        await g.computer("1", {"type": "click", "x": 1, "y": 1, "label": "Delete account"})
        await asyncio.wait_for(asked.wait(), 3)
        assert agent.state == AgentState.WAITING_CONFIRMATION
        await g.send(toolCallCancellation={"ids": ["1"]})
        await g.until(lambda: agent.state == AgentState.RUNNING)
        agent.stop()
        await asyncio.sleep(5)

    agent = make_agent(on_confirm=never_answers)
    async with FakeGemini(script) as g:
        await live(agent, g)
    assert agent.executor.done == []


async def test_live_resumes_after_a_dropped_connection(live):
    async def first(g):
        await g.send(sessionResumptionUpdate={"newHandle": "h-1", "resumable": True})
        await g.until(lambda: g.texts)
        await g.ws.close(1011, "internal")

    async def second(g):
        await g.until(lambda: len(g.texts) == 2)
        await g.call("9", "task_done", summary="ok")
        await asyncio.sleep(5)

    agent = make_agent()
    async with FakeGemini(first, second) as g:
        assert await live(agent, g, goal="x") == "ok"
        assert [s["sessionResumption"] for s in g.setups] == [{}, {"handle": "h-1"}]


async def test_live_a_dropped_connection_ends_the_typing(live):
    backend, typed = MagicMock(), []
    backend.position.return_value = (0, 0)
    backend.focused_window.return_value = FocusedWindow()

    def write(text, interval):
        time.sleep(0.01 * len(text))
        typed.append(text)

    async def first(g):
        await g.computer("1", {"type": "type", "text": "abcde " * 200})
        await g.until(lambda: typed)
        await g.ws.close(1011, "internal")

    async def second(g):
        await g.until(lambda: len(g.texts) == 2)
        before = len(typed)
        await g.computer("2", {"type": "press_key", "key": "tab"})  # must not revive it
        await g.until(lambda: "2" in g.results)
        await asyncio.sleep(0.4)
        assert len(typed) == before
        await g.call("9", "task_done", summary="ok")
        await asyncio.sleep(5)

    agent = make_agent()
    agent.config.action_speed = ActionSpeed.BALANCED
    agent.executor = ActionExecutor(agent.config, backend=backend)
    agent.executor.interrupted = lambda: agent.interrupted
    backend.write.side_effect = write
    async with FakeGemini(first, second) as g:
        assert await live(agent, g, goal="x") == "ok"
        assert g.problems == []


@pytest.mark.parametrize(
    "action",
    [
        {"type": "ask_user", "question": "Which file?"},  # these two would hang up on the user
        {"type": "done", "summary": "ok"},
        {"type": "click", "x": [500, 300], "y": 1},
        {"type": "call_mcp", "server": "s", "tool": "t", "arguments_json": 5},
    ],
)
async def test_live_conversation_survives_an_action_it_cannot_do(live, action):
    async def script(g):
        await g.computer("1", action)
        await g.until(lambda: "1" in g.results)
        await g.computer("2", {"type": "press_key", "key": "tab"})
        await g.until(lambda: "2" in g.results)
        agent.stop()
        await asyncio.sleep(5)

    agent = make_agent()
    async with FakeGemini(script) as g:
        await live(agent, g)
        assert "error" in g.results["1"] and "result" in g.results["2"]


async def test_live_rejected_setup_fails_once_without_leaking_the_key(live):
    async def script(g):
        await g.ws.close(1008, "bad key secret-key-123456")

    agent = make_agent()
    async with FakeGemini(script) as g:
        with pytest.raises(gl.LiveConnectionLost) as err:
            await live(agent, g, goal="x")
        assert len(g.setups) == 1
    assert "1008" in str(err.value) and "secret-key" not in str(err.value)


async def test_live_quiet_model_is_reminded_then_given_up(live):
    async def script(g):
        for n in range(1, 4):
            await g.until(lambda n=n: len(g.texts) == n)
            await g.send(serverContent={"outputTranscription": {"text": "Hmm."}, "turnComplete": True})
        await asyncio.sleep(5)

    agent = make_agent()
    async with FakeGemini(script) as g:
        assert "before confirming" in await live(agent, g, goal="x")


async def test_live_typed_text_reaches_the_model_and_static_screen_is_not_resent(live):
    async def script(g):
        await g.until(lambda: g.frames)
        await asyncio.sleep(0.4)
        assert len(g.frames) == 1
        agent.screen.shade = 200
        await g.until(lambda: len(g.frames) == 2)
        agent.steer("pakai warna biru")
        await g.until(lambda: g.texts == ["pakai warna biru"])
        agent.stop()
        await asyncio.sleep(5)

    agent = make_agent()
    async with FakeGemini(script) as g:
        assert await live(agent, g) == "Live session stopped."


async def test_changes_are_shown_at_once_but_not_more_than_one_per_second(live, monkeypatch):
    monkeypatch.setattr("aether_pilot.live.LiveRunner.FRAME_INTERVAL", 0.8)
    times = []

    async def script(g):
        await g.until(lambda: len(g.frames) == 1)
        await asyncio.sleep(1.0)
        for number in (2, 3):
            agent.screen.shade += 90
            changed = time.monotonic()
            await g.until(lambda number=number: len(g.frames) == number)
            times.append(time.monotonic() - changed)
        agent.stop()
        await asyncio.sleep(5)

    agent = make_agent()
    agent.screen.peek = lambda: agent.screen.capture().glance
    async with FakeGemini(script) as g:
        await live(agent, g)
    assert times[0] < 0.5  # the screen had been still for a while
    assert 0.6 < times[1]  # the API accepts no more


# --- Audio ------------------------------------------------------------------


class FakeSoundDevice:
    def __init__(self):
        self.streams = []
        outer = self

        class Stream:
            def __init__(self, **kw):
                self.kw = kw
                outer.streams.append(self)

            def start(self):
                pass

            stop = close = start

        self.RawInputStream = self.RawOutputStream = Stream


@pytest.fixture
def sd(monkeypatch):
    fake = FakeSoundDevice()
    monkeypatch.setitem(sys.modules, "sounddevice", fake)
    return fake


def tone(level, blocks=1):
    return array("h", [level, -level] * 400).tobytes() * blocks


@pytest.fixture
def no_echo_canceller(monkeypatch):
    monkeypatch.setitem(sys.modules, "livekit.rtc", None)


async def test_live_audio_flows_both_ways(live, sd, no_echo_canceller):
    async def script(g):
        await g.until(lambda: len(sd.streams) == 2)
        speaker, mic = sd.streams
        mic.kw["callback"](tone(900), 800, None, None)
        await g.until(lambda: tone(900) in g.audio)
        await g.send(serverContent={"modelTurn": {"parts": [
            {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": base64.b64encode(b"ab" * 4).decode()}}
        ]}})
        await g.until(lambda: agent.live.audio.is_playing)
        mic.kw["callback"](tone(900), 800, None, None)  # its own voice: must not be sent back
        await g.until(lambda: bytes(1600) in g.audio)
        out = bytearray(12)
        speaker.kw["callback"](out, 6, None, None)
        assert bytes(out) == b"ab" * 4 + bytes(4)
        agent.stop()
        await asyncio.sleep(5)

    agent = make_agent()
    async with FakeGemini(script) as g:
        await live(agent, g, audio_factory=voice.LiveAudio)
        assert g.audio.count(tone(900)) == 1


class Room:
    """A speaker and a microphone in one room, driven through the real audio callbacks."""

    def __init__(self, monkeypatch, echo=0.4, **kwargs):
        self.now, self.sent, self.recent = 0.0, [], array("h", bytes(2 * 16000))
        monkeypatch.setattr(voice.time, "monotonic", lambda: self.now)
        self.audio = voice.LiveAudio(self.sent.append, **kwargs)
        self.echo, self.random = echo, random.Random(1)

    def pass_time(self, seconds, user=None):
        """Let time go by while the user says `user` (or nothing). Returns what was sent."""
        first = len(self.sent)
        for block in range(round(seconds * 20)):
            out = bytearray(2400)
            self.audio._on_output(out, 1200, None, None)
            played = array("h", bytes(out))
            # 24 kHz to 16 kHz: the middle one of every three samples becomes an average
            for i in range(0, 1200, 3):
                self.recent.extend((played[i], (played[i + 1] + played[i + 2]) // 2))
            start = len(self.recent) - 800 - 960  # the sound arrives 60 ms later
            mic = array("h", bytes(1600))
            for i in range(800):
                heard = self.echo * (self.recent[start + i] + 0.3 * self.recent[start + i - 400])
                spoken = user[(block * 800 + i) % len(user)] if user else 0
                mic[i] = int(max(-32768, min(32767, heard + spoken + self.random.gauss(0, 20))))
            self.now += 0.05
            self.audio._on_input(mic.tobytes(), 800, None, None)
        return b"".join(self.sent[first:])


def speech(seconds, rate, pitch, loudness, seed):
    """Something with the rhythm and overtones of a voice."""
    rnd, samples, phase = random.Random(seed), array("h"), 0.0
    for _ in range(round(seconds * 6)):  # syllables
        strength = rnd.choice((0.0, 0.6, 1.0, 1.0)) * loudness
        tone_now, colour = pitch * rnd.uniform(0.85, 1.2), [rnd.uniform(0.1, 1) / k for k in range(1, 13)]
        length = rate // 6
        for i in range(length):
            phase += 2 * math.pi * tone_now / rate
            wave = sum(a * math.sin(k * phase) for k, a in enumerate(colour, start=1))
            samples.append(int(strength * wave * math.sin(math.pi * i / length)))
    return samples


def test_user_can_interrupt_without_headphones(monkeypatch):
    pytest.importorskip("livekit.rtc")
    echoes, heard = 0, 0
    for seed in range(6):
        room = Room(monkeypatch)
        assert room.audio.can_interrupt
        room.audio.play(speech(6, 24000, 120, 5000, seed=seed).tobytes())
        echoes += any(room.pass_time(4))
        user = speech(1.5, 16000, 210, 5000, seed=seed + 50)
        heard += voice.pcm16_rms(room.pass_time(1.5, user=user)) > 300
    assert heard >= 5
    assert echoes <= 2  # now and then a short burst of its own voice is left


def test_nothing_is_heard_while_muted(monkeypatch):
    pytest.importorskip("livekit.rtc")
    room = Room(monkeypatch)
    room.audio.muted = True
    assert not any(room.pass_time(1, user=speech(1, 16000, 210, 5000, seed=4)))


def test_microphone_is_silenced_without_echo_canceller(monkeypatch, no_echo_canceller):
    room = Room(monkeypatch)
    assert not room.audio.can_interrupt
    room.audio.play(speech(2, 24000, 120, 5000, seed=2).tobytes())
    user = speech(1, 16000, 210, 5000, seed=4)
    assert not any(room.pass_time(1, user=user))
    room.pass_time(1.5)
    assert any(room.pass_time(0.5, user=user))


def test_failing_echo_canceller_falls_back_to_silence(monkeypatch):
    class Broken:
        delay_ms = 0

        def played(self, *_):
            raise RuntimeError("gone")

        clean = played

    monkeypatch.setattr(voice, "EchoCanceller", Broken)
    room = Room(monkeypatch)
    room.audio.play(speech(1, 24000, 120, 5000, seed=2).tobytes())
    assert not any(room.pass_time(0.5))
    assert not room.audio.can_interrupt


def test_interruption_keeps_the_beginning_of_the_sentence():
    gate = voice.BargeInGate()
    quiet, loud = tone(20), tone(4000)
    for _ in range(gate.ADAPTING):
        assert not any(gate.feed(quiet, tone(1000), True))
    assert not any(gate.feed(loud, loud, True))  # one block may be left-over echo
    assert gate.feed(loud, loud, True).endswith(loud + loud)
    for _ in range(gate.CLOSE_AFTER - 1):
        assert gate.feed(quiet, quiet, True) == quiet  # a pause between words
    gate.feed(quiet, quiet, True)
    assert not any(gate.feed(quiet, quiet, True))


async def test_live_without_microphone_continues_as_text(live, monkeypatch):
    def broken(_self):
        raise voice.VoiceError("no mic")

    monkeypatch.setattr(voice.LiveAudio, "start", broken)

    async def script(g):
        await g.call("1", "task_done", summary="ok")
        await asyncio.sleep(5)

    agent = make_agent()
    async with FakeGemini(script) as g:
        assert await live(agent, g, goal="x", audio_factory=voice.LiveAudio) == "ok"


def test_recorder_stops_itself_after_speech_without_numpy(sd, monkeypatch):
    monkeypatch.setitem(sys.modules, "numpy", None)
    ended = []
    rec = voice.VoiceRecorder()
    rec.start(on_silence=lambda: ended.append(1))
    feed = sd.streams[0].kw["callback"]
    for level, blocks in ((0, 2), (60, 20), (4000, 20), (60, 23)):
        for _ in range(blocks):
            feed(tone(level), 800, None, None)
    assert ended == []  # 1.15 s of silence: a natural pause
    for _ in range(5):
        feed(tone(60), 800, None, None)
    assert ended == [1]
    wav = rec.stop()
    assert wav[:4] == b"RIFF" and len(wav) == 44 + 70 * 1600


def test_silence_detector_gives_up_without_speech():
    det = voice.SilenceDetector()
    blocks = 0
    while not det.feed(tone(80), 0.05):
        blocks += 1
    assert 7.5 < blocks * 0.05 < 8.5


# --- Step-by-step mode ------------------------------------------------------


class Provider:
    fast = False

    def __init__(self, *plans):
        self.plans, self.notes, self.started = list(plans), [], asyncio.Event()

    async def plan_step(self, *, steering_notes=None, **_):
        self.notes.append(list(steering_notes or []))
        self.started.set()
        plan = self.plans.pop(0)
        if plan == "slow":
            await asyncio.sleep(30)
        return AgentPlan(actions=[parse_action(a) for a in plan])

    async def aclose(self):
        pass


DONE = {"type": "done", "summary": "ok"}


async def test_new_instruction_replaces_a_slow_request_and_is_remembered():
    prov = Provider("slow", [{"type": "press_key", "key": "a"}], [DONE])
    agent = make_agent(prov)
    run = asyncio.create_task(agent.run("x"))
    await prov.started.wait()
    agent.steer("yang biru")
    assert await asyncio.wait_for(run, 3) == "ok"
    assert prov.notes == [[], ["yang biru"], ["yang biru"]]


async def test_stop_cancels_a_slow_request():
    prov = Provider("slow")
    agent = make_agent(prov)
    run = asyncio.create_task(agent.run("x"))
    await prov.started.wait()
    agent.stop()
    await asyncio.wait_for(run, 2)


async def test_new_instruction_drops_the_rest_of_the_plan():
    prov = Provider(
        [{"type": "wait", "seconds": 2}, {"type": "click", "x": 1, "y": 1, "label": "Next"}], [DONE]
    )
    agent = make_agent(prov)
    run = asyncio.create_task(agent.run("x"))
    await prov.started.wait()
    await asyncio.sleep(0.1)
    agent.steer("batal")
    await asyncio.wait_for(run, 3)
    assert [a.type.value for a in agent.executor.done] == ["done"]


async def test_batch_stops_when_something_opens_over_the_next_target(monkeypatch):
    world = {"ui": snap("Open", "Next", at=((100, 100), (500, 500)))}
    monkeypatch.setattr("aether_pilot.agent.capture_accessibility_snapshot", lambda *a, **k: world["ui"])
    prov = Provider(
        [{"type": "click_element", "element_id": 1}, {"type": "click_element", "element_id": 2}], [DONE]
    )
    agent = make_agent(prov, ax=True)

    def open_dialog(_action):
        world["ui"] = snap("Delete everything", at=((500, 500),))

    agent.executor.on_execute = open_dialog
    await asyncio.wait_for(agent.run("x"), 5)
    assert [a.type.value for a in agent.executor.done] == ["click", "done"]
    assert "screen changed" in agent.history[0].observation


async def test_batch_continues_when_targets_are_still_there(monkeypatch):
    ui = snap("Name", "City", at=((100, 100), (500, 500)))
    monkeypatch.setattr("aether_pilot.agent.capture_accessibility_snapshot", lambda *a, **k: ui)
    prov = Provider(
        [{"type": "type_element", "element_id": i, "text": "t"} for i in (1, 2)] + [], [DONE]
    )
    agent = make_agent(prov, ax=True)
    await asyncio.wait_for(agent.run("x"), 5)
    assert [a.type.value for a in agent.executor.done] == ["click", "type", "click", "type", "done"]


# --- Providers, schema, helper ----------------------------------------------


def _ok(text='{"actions": [{"type": "done", "summary": "ok"}]}'):
    return {"choices": [{"message": {"content": text}}], "content": [{"type": "text", "text": text}]}


@pytest.mark.parametrize(
    ("cls", "field"), [(OpenAIProvider, "reasoning_effort"), (AnthropicProvider, "output_config")]
)
async def test_fast_mode_asks_for_brief_thinking_and_survives_rejection(cls, field):
    seen = []

    def handler(request):
        body = json.loads(request.content)
        seen.append(field in body)
        return httpx.Response(400, text="unknown field") if field in body else httpx.Response(200, json=_ok())

    prov = cls(api_key="k", model="m")
    prov._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    frame = FakeScreen().capture()
    await prov.plan_step(goal="g", frame=frame, history=[])
    prov.fast = True
    await prov.plan_step(goal="g", frame=frame, history=[])
    await prov.plan_step(goal="g", frame=frame, history=[])
    assert seen == [False, True, False, False]


def test_live_schema_covers_every_action_field():
    fields = {name for model in PilotAction.__args__ for name in model.model_fields} - {"type", "arguments"}
    assert fields <= set(gl.ACTION_FIELDS)
    [call] = gl.parse_live_actions(
        {"actions": [{"type": "call_mcp", "server": "s", "tool": "t", "arguments_json": '{"a": 1}'}]}
    )
    assert call.arguments == {"a": 1}


def test_line_helper_stays_running_and_recovers():
    code = (
        "import sys, os, json, time\n"
        "for line in sys.stdin:\n"
        "    if line.strip() == 'hang': time.sleep(30)\n"
        "    print(json.dumps({'pid': os.getpid()}), flush=True)\n"
    )
    helper = _JsonLineHelper([sys.executable, "-c", code], timeout=0.5)
    first = helper.request("a")
    assert first and helper.request("b") == first
    assert helper.request("hang") is None
    again = helper.request("c")
    assert again and again != first
    helper.close()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows UI Automation")
def test_windows_helper_reads_a_real_window():
    import subprocess

    form = (
        "Add-Type -AssemblyName System.Windows.Forms; $f = New-Object Windows.Forms.Form; "
        "$f.Text = 'AetherTest'; $f.TopMost = $true; $b = New-Object Windows.Forms.Button; "
        "$b.Text = 'Simpan'; $f.Controls.Add($b); $f.Add_Shown({ $f.Activate() }); $f.ShowDialog()"
    )
    window = subprocess.Popen(["powershell", "-NoProfile", "-Command", form])
    replies = []
    try:
        deadline = time.monotonic() + 25
        while time.monotonic() < deadline:
            started = time.monotonic()
            reply = accessibility._WINDOWS_HELPER.request("0")
            replies.append((round(time.monotonic() - started, 2), reply))
            if reply and reply["title"] == "AetherTest" and (reply["items"] or reply["error"]):
                break
            time.sleep(0.5)
        print("UIA timings and replies:", replies)
        assert replies[-1][1]["error"] == "", replies
        assert any(i["name"] == "Simpan" and i["role"] == "button" for i in replies[-1][1]["items"])
        assert accessibility._WINDOWS_HELPER.request("focus") == {"name": "Simpan", "error": ""}
        started = time.monotonic()
        assert accessibility._WINDOWS_HELPER.request("0")["items"]
        assert time.monotonic() - started < 1  # only the first request pays for starting up
    finally:
        window.kill()
        accessibility._WINDOWS_HELPER.close()


async def test_live_button_requires_a_goalless_conversation(live):
    """Without a goal the model gets no way to 'finish' the conversation."""
    async def script(g):
        tools = g.setups[0]["tools"][0]["functionDeclarations"]
        assert [t["name"] for t in tools] == ["computer", "inspect_screen"]
        types = tools[0]["parameters"]["properties"]["actions"]["items"]["properties"]["type"]["enum"]
        assert not {"done", "ask_user", "run_shell", "call_mcp"} & set(types)
        agent.stop()
        await asyncio.sleep(5)

    agent = make_agent()
    async with FakeGemini(script) as g:
        await live(agent, g)
    assert not any(e.kind == EventKind.ERROR for e in agent.events)
