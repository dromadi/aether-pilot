"""Unit tests for multi-provider parsing, provider factory, and AetherAgent loop."""

from __future__ import annotations

from typing import Optional

import pytest
from PIL import Image

from aether_pilot.actions import (
    AgentPlan,
    AnnotateAction,
    ClickAction,
    DoneAction,
    TypeAction,
)
from aether_pilot.agent import AetherAgent, AgentEvent, EventKind
from aether_pilot.config import ActionSpeed, AetherConfig, ProviderName
from aether_pilot.executor import ActionExecutor
from aether_pilot.providers import (
    AnthropicProvider,
    BaseProvider,
    GeminiProvider,
    OpenAIProvider,
    OpenRouterProvider,
    StepHistoryItem,
    create_provider,
)
from aether_pilot.providers.base import extract_plan_from_text
from aether_pilot.screen import MonitorBounds, ScreenCapture, ScreenFrame


class _FakeBackend:
    """In-memory OS input backend for headless testing."""

    def __init__(self) -> None:
        self.pos = (0, 0)
        self.log: list[tuple] = []

    def position(self) -> tuple[int, int]:
        return self.pos

    def move_to(self, x: int, y: int, duration: float) -> None:
        self.pos = (x, y)
        self.log.append(("move", x, y))

    def click(self, x: int, y: int, clicks: int = 1, button: str = "left", duration: float = 0.0) -> None:
        self.pos = (x, y)
        self.log.append(("click", x, y, clicks, button))

    def drag(self, sx: int, sy: int, ex: int, ey: int, duration: float) -> None:
        self.pos = (ex, ey)
        self.log.append(("drag", sx, sy, ex, ey))

    def write(self, text: str, interval: float) -> None:
        self.log.append(("write", text))

    def press(self, key: str) -> None:
        self.log.append(("press", key))

    def hotkey(self, keys: list[str]) -> None:
        self.log.append(("hotkey", tuple(keys)))

    def scroll(self, direction: str, amount: int, x: Optional[int], y: Optional[int]) -> None:
        self.log.append(("scroll", direction, amount))


class _FakeScreen(ScreenCapture):
    def capture(self) -> ScreenFrame:
        img = Image.new("RGB", (1000, 1000), color=(15, 23, 42))
        return self.encode_image(img, MonitorBounds(0, 0, 1000, 1000))


class _ScriptedProvider(BaseProvider):
    name = "scripted"

    def __init__(self, plans: list[AgentPlan]) -> None:
        super().__init__(api_key="test", model="scripted")
        self._plans = list(plans)
        self.received_steering: list[list[str]] = []

    async def plan_step(
        self,
        goal: str,
        frame: ScreenFrame,
        history: list[StepHistoryItem],
        steering_notes: list[str] | None = None,
        custom_instructions: str = "",
        allow_shell: bool = False,
        mcp_tools_doc: str = "",
        ocr_context: str = "",
        screen_unchanged: bool = False,
    ) -> AgentPlan:
        self.received_steering.append(list(steering_notes or []))
        return self._plans.pop(0)


def test_extract_plan_from_markdown_fenced_json():
    raw = """Here is the plan:
    ```json
    {
      "thought": "Click the search bar and type query",
      "spoken_reply": "Searching now.",
      "actions": [
        {"type": "click", "x": 500, "y": 120, "label": "Search bar"},
        {"type": "type", "text": "aether pilot", "press_enter": true}
      ]
    }
    ```
    """
    plan = extract_plan_from_text(raw)
    assert plan.spoken_reply == "Searching now."
    assert len(plan.actions) == 2
    assert isinstance(plan.actions[0], ClickAction)
    assert isinstance(plan.actions[1], TypeAction)
    assert plan.actions[1].press_enter is True


def test_provider_factory_all_providers():
    assert isinstance(create_provider(AetherConfig(provider=ProviderName.GEMINI)), GeminiProvider)
    assert isinstance(create_provider(AetherConfig(provider=ProviderName.OPENAI)), OpenAIProvider)
    assert isinstance(create_provider(AetherConfig(provider=ProviderName.ANTHROPIC)), AnthropicProvider)
    assert isinstance(create_provider(AetherConfig(provider=ProviderName.OPENROUTER)), OpenRouterProvider)


@pytest.mark.asyncio
async def test_agent_executes_plan_and_annotations():
    config = AetherConfig(action_speed=ActionSpeed.FAST, confirm_risky_actions=True)
    backend = _FakeBackend()
    annotations: list[AnnotateAction] = []
    events: list[AgentEvent] = []

    executor = ActionExecutor(
        config=config,
        backend=backend,
        on_annotate=lambda act, mon: annotations.append(act),
    )

    provider = _ScriptedProvider(
        plans=[
            AgentPlan(
                thought="Highlight and click search",
                spoken_reply="Opening search.",
                actions=[
                    AnnotateAction(kind="box", x=500, y=200, text="Search"),
                    ClickAction(x=500, y=200, label="Search box"),
                    TypeAction(text="hello", press_enter=True),
                ],
            ),
            AgentPlan(
                thought="All done",
                spoken_reply="Search complete!",
                actions=[DoneAction(summary="Searched for hello.")],
            ),
        ]
    )

    agent = AetherAgent(
        config=config,
        provider=provider,
        screen=_FakeScreen(),
        executor=executor,
        on_event=events.append,
    )

    result = await agent.run("Search hello")
    assert result == "Searched for hello."
    assert len(annotations) == 1
    assert ("click", 500, 200, 1, "left") in backend.log
    assert ("write", "hello") in backend.log
    assert ("press", "enter") in backend.log
    assert any(ev.kind == EventKind.DONE for ev in events)


@pytest.mark.asyncio
async def test_agent_requires_confirmation_for_risky_click():
    config = AetherConfig(action_speed=ActionSpeed.FAST, confirm_risky_actions=True)
    backend = _FakeBackend()
    confirm_prompts: list[str] = []

    async def deny_all(action, reason: str) -> bool:
        confirm_prompts.append(reason)
        return False

    provider = _ScriptedProvider(
        plans=[
            AgentPlan(
                thought="Click delete",
                actions=[
                    ClickAction(x=400, y=400, label="Delete file permanently"),
                    DoneAction(summary="Finished safely."),
                ],
            )
        ]
    )

    agent = AetherAgent(
        config=config,
        provider=provider,
        screen=_FakeScreen(),
        executor=ActionExecutor(config=config, backend=backend),
        on_confirm=deny_all,
    )

    await agent.run("Clean up")
    assert len(confirm_prompts) == 1
    assert "Delete file permanently" in confirm_prompts[0]
    # Click was denied, so backend must NOT have clicked!
    assert backend.log == []
