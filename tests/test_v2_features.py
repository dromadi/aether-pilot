"""Tests for Aether Pilot v0.2.0 features: Ollama, Gemini Live, Click Approval, MCP, Android ADB."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from PIL import Image

from aether_pilot.actions import (
    AgentPlan,
    CallMCPAction,
    ClickAction,
    DoneAction,
    parse_action,
)
from aether_pilot.agent import AetherAgent, AgentEvent, EventKind
from aether_pilot.android import AndroidInputBackend
from aether_pilot.config import ActionSpeed, AetherConfig, ProviderName
from aether_pilot.executor import ActionExecutor
from aether_pilot.focus import FocusedWindow
from aether_pilot.providers import (
    BaseProvider,
    GeminiLiveSession,
    LiveSessionConfig,
    OllamaProvider,
    StepHistoryItem,
    create_provider,
)
from aether_pilot.safety import RiskLevel, SafetyPolicy
from aether_pilot.screen import MonitorBounds, ScreenCapture, ScreenFrame


class _FakeScreen(ScreenCapture):
    def capture(self) -> ScreenFrame:
        img = Image.new("RGB", (1000, 1000), color=(0, 0, 0))
        return self.encode_image(img, MonitorBounds(0, 0, 1000, 1000))


class _ScriptedProvider(BaseProvider):
    name = "scripted"

    def __init__(self, plans: list[AgentPlan]) -> None:
        super().__init__(api_key="test", model="scripted")
        self._plans = list(plans)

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
        return self._plans.pop(0)


def test_ollama_provider_requires_no_api_key():
    cfg = AetherConfig(provider=ProviderName.OLLAMA, model="qwen2.5vl:7b")
    assert cfg.requires_api_key() is False
    prov = create_provider(cfg)
    assert isinstance(prov, OllamaProvider)
    assert prov.model == "qwen2.5vl:7b"


def test_gemini_live_payload_builders():
    live = GeminiLiveSession(LiveSessionConfig(api_key="test-key"))
    setup = live.build_setup_payload()
    assert setup["setup"]["model"].startswith("models/gemini-")
    assert setup["setup"]["generationConfig"]["responseModalities"] == ["AUDIO"]
    media = live.build_media_payload("video", "image/jpeg", b"abc")
    assert media == {"realtimeInput": {"video": {"mimeType": "image/jpeg", "data": "YWJj"}}}


def test_strict_click_approval_mode():
    policy = SafetyPolicy(confirm_risky_actions=True, click_approval_mode=True)
    # Even a completely benign click requires explicit approval in strict mode
    verdict = policy.evaluate(ClickAction(x=250, y=300, label="Refresh button"))
    assert verdict.level == RiskLevel.CONFIRM
    assert "Refresh button" in verdict.reason


@pytest.mark.asyncio
async def test_agent_emits_click_preview_coordinates_and_calls_mcp():
    cfg = AetherConfig(
        action_speed=ActionSpeed.FAST,
        click_approval_mode=True,
    )
    events: list[AgentEvent] = []
    mcp_calls: list[tuple] = []

    class _FakeMCPManager:
        def format_tools_prompt(self) -> str:
            return "- server='fs', tool='list_dir'"

        async def call(self, server: str, tool: str, arguments: dict) -> str:
            mcp_calls.append((server, tool, arguments))
            return "file1.txt, file2.txt"

    async def approve_all(action, reason: str) -> bool:
        return True

    # Validate CallMCPAction parsing
    mcp_action = parse_action(
        {"type": "call_mcp", "server": "fs", "tool": "list_dir", "arguments": {"path": "."}}
    )
    assert isinstance(mcp_action, CallMCPAction)

    provider = _ScriptedProvider(
        plans=[
            AgentPlan(
                thought="Call MCP and click",
                actions=[
                    mcp_action,
                    ClickAction(x=500, y=500, label="OK button"),
                    DoneAction(summary="All done!"),
                ],
            )
        ]
    )

    fake_backend = MagicMock()
    fake_backend.position.return_value = (0, 0)
    fake_backend.focused_window.return_value = FocusedWindow()

    agent = AetherAgent(
        config=cfg,
        provider=provider,
        screen=_FakeScreen(),
        executor=ActionExecutor(config=cfg, backend=fake_backend),
        mcp_manager=_FakeMCPManager(),  # type: ignore[arg-type]
        on_event=events.append,
        on_confirm=approve_all,
    )

    result = await agent.run("List files and click OK")
    assert result == "All done!"
    assert mcp_calls == [("fs", "list_dir", {"path": "."})]

    confirm_events = [e for e in events if e.kind == EventKind.CONFIRM_REQUEST]
    assert len(confirm_events) == 1
    assert confirm_events[0].metadata["preview_x"] == 500
    assert confirm_events[0].metadata["preview_y"] == 500


def test_android_input_backend_adb_commands():
    backend = AndroidInputBackend(serial="emulator-5554")
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        backend.click(300, 600)
        backend.write("hello world", interval=0.0)
        backend.press("back")

        cmds = [call.args[0] for call in mock_run.call_args_list]
        assert cmds[0] == ["adb", "-s", "emulator-5554", "shell", "input", "tap", "300", "600"]
        assert cmds[1] == ["adb", "-s", "emulator-5554", "shell", "input", "text", "hello%sworld"]
        assert cmds[2] == ["adb", "-s", "emulator-5554", "shell", "input", "keyevent", "4"]
