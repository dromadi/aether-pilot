"""Acting while the model writes, and looking at the screen at the right moment."""

from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from PIL import Image, ImageDraw
from test_live import BOUNDS, FakeScreen, make_agent, snap

from aether_pilot import accessibility
from aether_pilot.actions import AgentPlan, parse_action
from aether_pilot.agent import EventKind
from aether_pilot.browser_bridge import BrowserCDPBridge
from aether_pilot.config import ActionSpeed
from aether_pilot.providers import (
    AnthropicProvider,
    GeminiProvider,
    OllamaProvider,
    OpenAIProvider,
    ProviderError,
)
from aether_pilot.providers.base import read_plan_json
from aether_pilot.providers.streaming import PlanReader
from aether_pilot.screen import Glance, ScreenCapture

CLICK = {"type": "click", "x": 1, "y": 2, "label": "Buka"}
TYPE = {"type": "type", "text": 'a "b" {c} ]'}
MCP = {"type": "call_mcp", "server": "s", "tool": "t", "arguments": {"a": [{"b": "}"}], "n": 1.5}}
DONE = {"type": "done", "summary": "Beres"}
PLAN = {"thought": 'x "actions": [{"type": "wait"}] y', "spoken_reply": "Oke", "actions": [CLICK, TYPE, MCP]}


# --- Reading a plan that is still being written -----------------------------


@pytest.mark.parametrize("size", [1, 2, 7, 1000])
def test_plan_reader_finds_actions_as_they_complete(size):
    text = json.dumps(PLAN, indent=1)
    reader, found = PlanReader(), []
    for i in range(0, len(text), size):
        new = reader.feed(text[i : i + size])
        if size == 1 and new:
            assert len(new) == 1 and text[i] == "}"  # neither early nor late
        found += new
    assert found == [CLICK, TYPE, MCP]
    assert reader.fields == {"thought": PLAN["thought"], "spoken_reply": "Oke"}
    assert reader.finish(read_plan_json(text)) == []


@pytest.mark.parametrize(
    "text",
    [
        "```json\n" + json.dumps({"actions": [CLICK, DONE]}) + "\n```",
        "Tombol {itu} ada di kiri.\n" + json.dumps({"actions": [CLICK, DONE]}),
        json.dumps({"actions": [CLICK, DONE]})[:-2] + ",]}",
        json.dumps({"actions": [CLICK, "?", DONE], "thought": "after"}),
    ],
)
def test_unusual_answers_still_give_the_whole_plan(text):
    reader = PlanReader()
    early = [a for char in text for a in reader.feed(char)]
    assert early + reader.finish(read_plan_json(text)) == [CLICK, DONE]


def test_an_answer_with_two_plans_is_refused():
    text = f'{{"actions": [{json.dumps(CLICK)}], "actions": [{json.dumps(DONE)}]}}'
    reader = PlanReader()
    reader.feed(text)
    with pytest.raises(ValueError, match="more than one"):
        reader.finish(read_plan_json(text))


# --- Each provider's streaming format ---------------------------------------


def sse(events):
    return "".join(f"event: x\ndata: {json.dumps(e)}\n\n" for e in events) + ": ping\n\ndata: [DONE]\n\n"


def openai_body(parts):
    return sse([{"choices": [{"delta": {"content": p}}]} for p in parts] + [{"choices": []}])


STREAMS = {
    "openai": (lambda: OpenAIProvider("k-123456", "m"), openai_body),
    "gemini": (
        lambda: GeminiProvider("k-123456", "m"),
        lambda parts: sse(
            [{"candidates": [{"content": {"parts": [{"text": "{", "thought": True}]}}]}]
            + [{"candidates": [{"content": {"parts": [{"text": p}]}}]} for p in parts]
            + [{"candidates": [{"finishReason": "STOP"}], "usageMetadata": {}}]
        ),
    ),
    "anthropic": (
        lambda: AnthropicProvider("k-123456", "m"),
        lambda parts: sse(
            [{"type": "message_start", "message": {}}, {"type": "ping"}]
            + [{"type": "content_block_delta", "delta": {"type": "thinking_delta", "thinking": "{"}}]
            + [{"type": "content_block_delta", "delta": {"type": "text_delta", "text": p}} for p in parts]
            + [{"type": "message_delta", "delta": {"stop_reason": "end_turn"}}, {"type": "message_stop"}]
        ),
    ),
    "ollama": (
        lambda: OllamaProvider("m"),
        lambda parts: "".join(json.dumps({"message": {"content": p}, "done": False}) + "\n" for p in parts),
    ),
}
TEXT = json.dumps(PLAN)
PARTS = [TEXT[i : i + 9] for i in range(0, len(TEXT), 9)]


def connect(provider, *replies):
    """Answer each request with the next reply; remember what was asked."""
    asked, queue = [], list(replies)

    def handler(request):
        asked.append((request.url, json.loads(request.content)))
        reply = queue.pop(0)
        return reply if isinstance(reply, httpx.Response) else httpx.Response(200, content=reply)

    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return asked


async def read(provider):
    stream = provider.stream_plan(goal="g", frame=FakeScreen().capture(), history=[])
    await stream.finished()
    return stream


@pytest.mark.parametrize("name", STREAMS)
async def test_providers_stream(name):
    make, body = STREAMS[name]
    provider = make()
    asked = connect(provider, body(PARTS))
    stream = await read(provider)
    assert stream.error is None
    assert stream.plan == AgentPlan(
        thought=PLAN["thought"], spoken_reply="Oke", actions=[parse_action(a) for a in PLAN["actions"]]
    )
    url, payload = asked[0]
    if name == "gemini":
        assert url.path.endswith(":streamGenerateContent") and url.params["alt"] == "sse"
    else:
        assert payload["stream"] is True


async def test_model_that_cannot_stream_is_asked_normally():
    provider = OpenAIProvider("k", "m")
    refused = httpx.Response(400, text="must be verified to stream this model")
    whole = {"choices": [{"message": {"content": TEXT}}]}
    asked = connect(provider, refused, httpx.Response(200, json=whole), httpx.Response(200, json=whole))
    for _ in range(2):
        stream = await read(provider)
        assert stream.error is None and len(stream.plan.actions) == 3
    assert ["stream" in payload for _, payload in asked] == [True, False, False]


async def test_rejected_brief_options_do_not_turn_streaming_off():
    provider = OpenAIProvider("k", "m")
    provider.fast = True
    no = httpx.Response(400, text="unknown option")
    whole = httpx.Response(200, json={"choices": [{"message": {"content": TEXT}}]})
    asked = connect(provider, no, httpx.Response(400, text="unknown option"), whole, openai_body(PARTS))
    for _ in range(2):
        assert len((await read(provider)).plan.actions) == 3
    used = [("stream" in p, "reasoning_effort" in p) for _, p in asked]
    assert used == [(True, True), (False, True), (False, False), (True, False)]


async def test_server_that_ignores_streaming():
    provider = OpenAIProvider("k", "m")
    connect(provider, httpx.Response(200, json={"choices": [{"message": {"content": TEXT}}]}))
    assert len((await read(provider)).plan.actions) == 3


async def test_broken_answers_are_repeated_only_while_nothing_was_done(monkeypatch):
    monkeypatch.setattr("aether_pilot.providers.base.asyncio.sleep", lambda _s: asyncio.wait_for(_noop(), 1))
    overloaded = 'data: {"error": {"message": "overloaded k-123456"}}\n\n'
    provider = OpenAIProvider("k-123456", "m")
    asked = connect(provider, openai_body(PARTS[:1]).replace("data: [DONE]\n\n", overloaded), openai_body(PARTS))
    stream = await read(provider)
    assert stream.error is None and len(stream.plan.actions) == 3 and len(asked) == 2

    asked = connect(provider, openai_body(PARTS[:-5]).replace("data: [DONE]\n\n", overloaded), openai_body(PARTS))
    stream = await read(provider)
    assert [a.type.value for a in stream.plan.actions] == ["click", "type"] and len(asked) == 1
    assert isinstance(stream.error, ProviderError)
    assert "overloaded" in str(stream.error) and "k-123456" not in str(stream.error)


async def _noop():
    pass


async def test_blocked_gemini_request_says_why():
    provider = GeminiProvider("k", "m")
    connect(provider, sse([{"promptFeedback": {"blockReason": "SAFETY"}}]))
    assert "SAFETY" in str((await read(provider)).error)


async def test_connection_is_kept_open_between_steps():
    provider = OpenAIProvider("k", "m")
    assert provider._get_client()._transport._pool._keepalive_expiry >= 60
    await provider.aclose()


# --- The agent acts on a plan that is not finished --------------------------


class SlowWriter(OpenAIProvider):
    """Writes one action, then waits until the test allows the rest."""

    def __init__(self, *plans):
        super().__init__("k", "m")
        self.plans, self.go_on, self.thinking = list(plans), asyncio.Event(), []
        self.closed = False

    async def _stream_text(self, request):
        self.thinking.append("brief" if self.fast else "full")
        head, tail = self.plans.pop(0)
        try:
            yield head
            await self.go_on.wait()
            yield tail
        except (asyncio.CancelledError, GeneratorExit):
            self.closed = True
            raise


def halves(*actions, after=1, end="]}"):
    head = '{"thought": "t", "actions": [' + "".join(json.dumps(a) + ", " for a in actions[:after])
    return head, ", ".join(json.dumps(a) for a in actions[after:]) + end


async def until(condition):
    deadline = time.monotonic() + 5
    while not condition():
        assert time.monotonic() < deadline, "waited too long"
        await asyncio.sleep(0.01)


async def test_first_action_runs_before_the_plan_is_complete():
    writer = SlowWriter(halves(CLICK, DONE))
    agent = make_agent(writer)
    run = asyncio.create_task(agent.run("g"))
    await until(lambda: agent.executor.done)
    assert not run.done()
    writer.go_on.set()
    assert await run == "Beres"
    assert [a.type.value for a in agent.executor.done] == ["click", "done"]


async def test_stop_and_new_instructions_do_not_wait_for_the_model():
    writer = SlowWriter(halves(CLICK, TYPE), halves(DONE, after=0))
    agent = make_agent(writer)
    run = asyncio.create_task(agent.run("g"))
    await until(lambda: agent.executor.done)
    agent.steer("jangan")
    await until(lambda: len(writer.thinking) == 2)
    assert writer.closed  # the first answer is not paid for any longer
    writer.go_on.set()
    assert await run == "Beres"
    assert [a.type.value for a in agent.executor.done] == ["click", "done"]


@pytest.mark.parametrize(
    "action",
    [
        {"type": "browser_navigate", "url": "https://slow.test"},
        {"type": "browser_click", "selector": "a", "label": "Buka"},
        {"type": "browser_type", "selector": "input", "text": "x"},
        {"type": "browser_read"},
    ],
)
async def test_stop_does_not_wait_for_a_slow_page(action):
    started = asyncio.Event()

    class SlowPage(BrowserCDPBridge):
        async def probe_active_page_ws(self, timeout=0.35):
            return "ws://page"

        async def _cdp_call(self, ws_url, method, params):
            started.set()
            await asyncio.sleep(20)

        async def describe_selector(self, selector):
            return "Buka"

    writer = SlowWriter(halves(action, DONE))
    writer.go_on.set()
    agent = make_agent(writer)
    agent.browser_bridge = SlowPage()
    run = asyncio.create_task(agent.run("g"))
    await asyncio.wait_for(started.wait(), 5)
    before = len(agent.events)
    agent.stop()
    await asyncio.wait_for(run, 2)
    assert agent.executor.done == []
    assert not [e for e in agent.events[before:] if e.kind == EventKind.ERROR]


async def test_risky_action_in_an_unfinished_plan_still_needs_permission():
    asked = []

    async def deny(action, reason):
        asked.append(action.label)
        return False

    writer = SlowWriter(halves({**CLICK, "label": "Hapus semua"}, DONE))
    agent = make_agent(writer, on_confirm=deny)
    run = asyncio.create_task(agent.run("g"))
    await until(lambda: asked)
    writer.go_on.set()
    await run
    assert [a.type.value for a in agent.executor.done] == ["done"]


async def test_unreadable_rest_is_reported_and_nothing_is_repeated():
    writer = SlowWriter(halves(CLICK, {"type": "terbang"}), halves(DONE, after=0))
    writer.go_on.set()
    agent = make_agent(writer)
    assert await agent.run("g") == "Beres"
    assert [a.type.value for a in agent.executor.done] == ["click", "done"]
    assert "could not be read" in agent.history[0].observation


async def test_what_it_says_last_is_still_said():
    writer = SlowWriter(halves(DONE, end='], "spoken_reply": "Sudah"}'))
    writer.go_on.set()
    agent = make_agent(writer)
    await agent.run("g")
    assert [e.message for e in agent.events if e.kind == EventKind.SPOKEN] == ["Sudah"]


async def test_balanced_thinks_longer_only_when_it_matters():
    missing = {"type": "click_element", "element_id": 99}
    plans = [halves(a, after=0) for a in (CLICK, TYPE, missing, CLICK, DONE)]
    for speed, expected in (
        (ActionSpeed.BALANCED, ["full", "brief", "brief", "full", "brief"]),
        (ActionSpeed.FAST, ["brief"] * 5),
        (ActionSpeed.DELIBERATE, ["full"] * 5),
    ):
        writer = SlowWriter(*plans)
        writer.go_on.set()
        agent = make_agent(writer)
        agent.config.action_speed = speed
        agent.screen.capture = lambda screen=agent.screen: _next_shade(screen)
        await agent.run("g")
        assert writer.thinking == expected, speed


def _next_shade(screen):
    screen.shade += 40
    return FakeScreen.capture(screen)


# --- Looking at the right moment --------------------------------------------


class MovingScreen(FakeScreen):
    """Shows `picture(seconds since the last action)`."""

    def __init__(self, picture):
        super().__init__()
        self.picture, self.acted_at = picture, float("inf")

    def draw(self):
        image = Image.new("RGB", (640, 360), "white")
        x = self.picture(time.monotonic() - self.acted_at)
        if x is not None:
            ImageDraw.Draw(image).rectangle((x, 100, x + 60, 160), fill="black")
        return image

    def capture(self):
        return self.encode_image(self.draw(), BOUNDS)

    def peek(self):
        return self._glance(self.draw(), BOUNDS, *self.own_marks())


async def settle_after_action(picture, agent=None):
    agent = agent or make_agent()
    agent.config.action_speed = ActionSpeed.BALANCED
    agent.screen = MovingScreen(picture)

    async def act():
        await asyncio.sleep(0.05)
        agent.screen.acted_at = time.monotonic()

    await agent._acting(act())
    started = time.monotonic()
    await agent.settle()
    return time.monotonic() - started, agent


async def test_settle_waits_for_the_screen_to_come_to_rest():
    quick, _ = await settle_after_action(lambda t: 300 if t > 0 else None)
    nothing, _ = await settle_after_action(lambda t: None)
    assert nothing > 0.28
    assert 0.1 < quick < nothing  # it reacted at once, so there is no need for the full pause
    slow, _ = await settle_after_action(lambda t: min(500, max(0, t) * 700))
    assert slow > 0.75  # a window slides in for 0.7 s; the old pause ended half-way


async def test_settle_does_not_wait_for_a_video_every_time():
    def video(t):
        return (time.monotonic() * 600) % 500

    first, agent = await settle_after_action(video)
    second, _ = await settle_after_action(video, agent)
    assert first > 1.4 and second < first / 2


async def test_own_window_and_click_marks_do_not_count_as_changes():
    screen = MovingScreen(lambda t: None)
    screen.own_window = lambda: (0, 700, 1000, 1000)
    screen.own_marks = lambda: ((400, 200, 700, 500),)
    before = screen.peek()
    first = screen.capture()

    def status_changed():
        image = Image.new("RGB", (640, 360), "white")
        ImageDraw.Draw(image).rectangle((100, 280, 500, 340), fill="black")
        return image

    screen.draw = status_changed
    assert not screen.peek().differs_from(before)
    assert not screen.capture().changed_from_previous
    screen.draw = lambda: Image.new("RGB", (640, 360), "gray")
    assert screen.peek().differs_from(before) and screen.capture().changed_from_previous
    assert first.glance.own_areas == ((0, 63, 161, 91),)


async def test_target_that_moved_while_the_model_was_thinking(monkeypatch):
    """The button at (500, 500) became another one between looking and clicking."""
    looks = [snap("Simpan"), snap("Hapus")]
    monkeypatch.setattr(accessibility, "capture_accessibility_snapshot", None)
    monkeypatch.setattr("aether_pilot.agent.capture_accessibility_snapshot", lambda *a, **k: looks.pop(0))
    writer = SlowWriter(halves({"type": "click_element", "element_id": 1}, after=0), halves(DONE, after=0))
    writer.go_on.set()
    agent = make_agent(writer, ax=True)
    agent.screen = MovingScreen(lambda t: None)
    changed = Glance(Image.new("L", (160, 90), 0))
    agent.screen.peek = lambda: changed
    looks.append(snap("Hapus"))
    await agent.run("g")
    assert [a.type.value for a in agent.executor.done] == ["done"]
    assert "screen changed" in agent.history[0].observation


async def test_navigation_waits_for_the_page_not_for_the_clock(monkeypatch):
    bridge = BrowserCDPBridge()
    states = ["loading"] * 3 + ["complete"]

    async def ready(*_a, **_k):
        return "ws://x"

    async def evaluate(expression, ws_url=None):
        assert expression == "document.readyState"
        return states.pop(0)

    monkeypatch.setattr(bridge, "probe_active_page_ws", ready)
    monkeypatch.setattr(bridge, "_eval_js", evaluate)
    started = time.monotonic()
    await bridge.wait_until_loaded()
    assert states == [] and time.monotonic() - started < 0.5


def test_capture_and_glance_agree_on_a_large_screen():
    noise = Image.effect_noise((3840, 2160), 60).convert("RGB")
    screen = ScreenCapture()
    frame = screen.encode_image(noise, BOUNDS)
    assert frame.width == 1280
    assert not screen._glance(noise, BOUNDS).differs_from(frame.glance)
