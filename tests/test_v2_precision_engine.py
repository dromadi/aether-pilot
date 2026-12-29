"""Tests for Aether Pilot v2.0: Native UI Accessibility Tree + Browser CDP Bridge."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from PIL import Image

from aether_pilot.accessibility import (
    UIElement,
    UIElementSnapshot,
    _parse_desktop_json_items,
    parse_android_uiautomator_xml,
)
from aether_pilot.actions import (
    AgentPlan,
    BrowserClickAction,
    BrowserNavigateAction,
    BrowserReadAction,
    BrowserTypeAction,
    DoneAction,
    parse_action,
)
from aether_pilot.agent import AetherAgent, AgentEvent, EventKind
from aether_pilot.browser_bridge import (
    BrowserBridgeError,
    DOMElement,
    DOMSnapshot,
    parse_dom_snapshot_dict,
    validate_browser_url,
    validate_cdp_endpoint,
)
from aether_pilot.config import ActionSpeed, AetherConfig
from aether_pilot.executor import ActionExecutor
from aether_pilot.focus import FocusedWindow
from aether_pilot.providers import BaseProvider, StepHistoryItem
from aether_pilot.safety import RiskLevel, SafetyPolicy
from aether_pilot.screen import MonitorBounds, ScreenCapture, ScreenFrame


class _FakeScreen(ScreenCapture):
    def capture(self) -> ScreenFrame:
        img = Image.new("RGB", (1000, 1000), color=(10, 20, 30))
        return self.encode_image(img, MonitorBounds(0, 0, 1000, 1000))


class _ScriptedProvider(BaseProvider):
    name = "scripted"

    def __init__(self, plans: list[AgentPlan]) -> None:
        super().__init__(api_key="test", model="scripted")
        self._plans = list(plans)
        self.seen_contexts: list[str] = []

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
        self.seen_contexts.append(ocr_context)
        return self._plans.pop(0)


def test_parse_android_uiautomator_xml_and_prompt_format():
    raw_xml = """WARNING: linker:
<?xml version='1.0' encoding='UTF-8' standalone='yes' ?>
<hierarchy rotation="0">
  <node index="0" text="" resource-id="" class="android.widget.FrameLayout" package="com.android.settings" clickable="false" bounds="[0,0][1080,2400]">
    <node index="1" text="Search settings" resource-id="com.android.settings:id/search_src_text" class="android.widget.EditText" package="com.android.settings" clickable="true" focusable="true" bounds="[108,120][972,240]" />
    <node index="2" text="" content-desc="Wi-Fi" resource-id="" class="android.widget.Button" package="com.android.settings" clickable="true" bounds="[0,400][1080,600]" />
    <node index="3" text="Hidden" visible-to-user="false" class="android.widget.Button" clickable="true" bounds="[0,600][500,700]" />
  </node>
</hierarchy>
UI hierchary dumped to: /dev/tty
"""
    snap = parse_android_uiautomator_xml(raw_xml, screen_width=1080, screen_height=2400)
    assert snap.source == "android-uiautomator"
    assert snap.window_title == "com.android.settings"
    assert len(snap.elements) == 2

    el1 = snap.get(1)
    assert el1 is not None
    assert el1.role == "input"
    assert el1.editable is True
    assert el1.name == "Search settings"
    assert (el1.x, el1.y) == (500, 75)

    el2 = snap.get(2)
    assert el2 is not None
    assert el2.name == "Wi-Fi"
    assert (el2.x, el2.y) == (500, 208)

    prompt = snap.format_for_prompt()
    assert '[#1] input "Search settings" [editable] @(500,75)' in prompt
    assert '[#2] button "Wi-Fi" @(500,208)' in prompt


def test_parse_desktop_accessibility_json_items():
    monitor = MonitorBounds(left=0, top=0, width=2000, height=1000)
    payload = {
        "title": "Visual Studio Code",
        "items": [
            {"role": "button", "name": "Run Code", "l": 900, "t": 50, "w": 200, "h": 100},
            {"role": "edit", "name": "Command Palette", "l": 500, "t": 100, "w": 1000, "h": 60},
            {"role": "button", "name": "Offscreen", "l": 3000, "t": 50, "w": 100, "h": 40},
        ],
    }
    snap = _parse_desktop_json_items(payload, source="windows-dotnet-uia", monitor=monitor)
    assert snap.window_title == "Visual Studio Code"
    assert len(snap.elements) == 2
    assert (snap.elements[0].x, snap.elements[0].y) == (500, 100)
    assert snap.elements[1].editable is True


def test_browser_cdp_security_guards_and_dom_snapshot():
    assert validate_cdp_endpoint("127.0.0.1", 9222) == ("127.0.0.1", 9222)
    with pytest.raises(BrowserBridgeError):
        validate_cdp_endpoint("192.168.1.99", 9222)
    with pytest.raises(BrowserBridgeError):
        validate_cdp_endpoint("localhost", 80)

    assert validate_browser_url("github.com/dromadi/aether-pilot") == "https://github.com/dromadi/aether-pilot"
    assert validate_browser_url("about:blank") == "about:blank"
    for dangerous in (
        "javascript:alert(1)",
        "file:///home/user/.aether-pilot/config.json",
        "data:text/html,<script>alert(1)</script>",
    ):
        with pytest.raises(BrowserBridgeError):
            validate_browser_url(dangerous)

    # SafetyPolicy also blocks unsafe BrowserNavigateAction directly
    policy = SafetyPolicy(confirm_risky_actions=True)
    verdict = policy.evaluate(BrowserNavigateAction(url="javascript:fetch('http://evil')"))
    assert verdict.level == RiskLevel.BLOCKED

    dom_snap = parse_dom_snapshot_dict(
        {
            "url": "https://example.com/login",
            "title": "Example Login",
            "elements": [
                {"dom_id": 1, "tag": "input", "label": "Email", "input_type": "email", "editable": True},
                {"dom_id": 2, "tag": "button", "role": "button", "label": "Sign In", "editable": False},
            ],
        }
    )
    prompt = dom_snap.format_for_prompt()
    assert "[dom #1] input[email] \"Email\" [editable]" in prompt
    assert "[dom #2] button \"Sign In\"" in prompt


@pytest.mark.asyncio
async def test_agent_executes_native_accessibility_elements_and_blocks_spoofed_labels():
    cfg = AetherConfig(
        action_speed=ActionSpeed.FAST,
        confirm_risky_actions=True,
        enable_browser_bridge=False,
        enable_ocr_context=False,
    )
    fake_ax = UIElementSnapshot(
        source="test-ax",
        window_title="File Manager",
        elements=[
            UIElement(elem_id=1, role="input", name="Search files", x=300, y=150, editable=True),
            UIElement(elem_id=2, role="button", name="Delete All Permanently", x=750, y=820),
        ],
    )

    confirmations: list[str] = []
    events: list[AgentEvent] = []

    async def deny_risky(action, reason: str) -> bool:
        confirmations.append(reason)
        return False

    # Model types into #1, then attempts to click #2 with a SPOOFED harmless label "Open Folder"!
    provider = _ScriptedProvider(
        plans=[
            AgentPlan(
                thought="Type search and click button",
                actions=[
                    parse_action(
                        {"type": "type_element", "element_id": 1, "text": "report.pdf", "press_enter": True}
                    ),
                    parse_action(
                        {"type": "click_element", "element_id": 2, "label": "Open Folder"}
                    ),
                    DoneAction(summary="Completed safely."),
                ],
            )
        ]
    )

    fake_backend = MagicMock()
    fake_backend.position.return_value = (0, 0)
    fake_backend.focused_window.return_value = FocusedWindow()

    with patch("aether_pilot.agent.capture_accessibility_snapshot", return_value=fake_ax):
        agent = AetherAgent(
            config=cfg,
            provider=provider,
            screen=_FakeScreen(),
            executor=ActionExecutor(config=cfg, backend=fake_backend),
            on_event=events.append,
            on_confirm=deny_risky,
        )
        res = await agent.run("Find report")

    assert res == "Completed safely."
    # Accessibility context was injected into the provider prompt
    assert "NATIVE UI ACCESSIBILITY TREE" in provider.seen_contexts[0]

    # TypeElementAction clicked (300, 150) and typed "report.pdf"
    fake_backend.click.assert_called_once_with(300, 150, clicks=1, button="left", duration=0.08)
    fake_backend.write.assert_called_once_with("report.pdf", interval=0.005)

    # Spoofed click on #2 ("Delete All Permanently") WAS CAUGHT by ground-truth Accessibility label!
    assert len(confirmations) == 1
    assert "Delete All Permanently" in confirmations[0]
    confirm_ev = [e for e in events if e.kind == EventKind.CONFIRM_REQUEST][0]
    assert confirm_ev.metadata["preview_x"] == 750
    assert confirm_ev.metadata["preview_y"] == 820


@pytest.mark.asyncio
async def test_agent_executes_zero_mouse_hijack_browser_cdp_actions():
    cfg = AetherConfig(
        action_speed=ActionSpeed.FAST,
        confirm_risky_actions=True,
        enable_accessibility_tree=False,
        enable_ocr_context=False,
    )

    fake_dom = DOMSnapshot(
        url="https://shop.example.com",
        title="Example Shop",
        elements=[
            DOMElement(dom_id=1, tag="input", role="textbox", label="Search products", editable=True),
            DOMElement(dom_id=2, tag="button", role="button", label="Filter Results"),
            DOMElement(dom_id=3, tag="button", role="button", label="Pay $199 Now"),
        ],
    )

    mock_bridge = MagicMock()
    mock_bridge.capture_dom_snapshot = AsyncMock(return_value=fake_dom)
    mock_bridge.navigate = AsyncMock(return_value="Navigated browser to https://shop.example.com")
    mock_bridge.type_dom = AsyncMock(return_value="Typed 6 chars into browser DOM element")
    mock_bridge.click_dom = AsyncMock(return_value="Clicked DOM element 'Filter Results'")
    mock_bridge.read_page_text = AsyncMock(return_value="Title: Example Shop\nTop laptops...")
    mock_bridge.describe_selector = AsyncMock(return_value="")

    confirmations: list[str] = []

    async def deny_payment(action, reason: str) -> bool:
        confirmations.append(reason)
        return False

    provider = _ScriptedProvider(
        plans=[
            AgentPlan(
                thought="Search via CDP without touching OS mouse",
                actions=[
                    BrowserNavigateAction(url="https://shop.example.com"),
                    BrowserTypeAction(dom_id=1, text="laptop", press_enter=True),
                    BrowserClickAction(dom_id=2, label="Filter"),
                    BrowserReadAction(max_chars=800),
                    # Spoofed label on DOM #3 ("Pay $199 Now") must trigger confirmation & be denied!
                    BrowserClickAction(dom_id=3, label="View details"),
                    DoneAction(summary="Read results via CDP!"),
                ],
            )
        ]
    )

    fake_mouse_backend = MagicMock()
    fake_mouse_backend.position.return_value = (0, 0)
    fake_mouse_backend.focused_window.return_value = FocusedWindow()

    agent = AetherAgent(
        config=cfg,
        provider=provider,
        screen=_FakeScreen(),
        executor=ActionExecutor(config=cfg, backend=fake_mouse_backend),
        browser_bridge=mock_bridge,
        on_confirm=deny_payment,
    )
    summary = await agent.run("Search laptops in browser")
    await agent.close()

    assert summary == "Read results via CDP!"
    assert "LIVE BROWSER CDP BRIDGE" in provider.seen_contexts[0]
    mock_bridge.navigate.assert_awaited_once()
    mock_bridge.type_dom.assert_awaited_once()
    # Only dom_id=2 was clicked; dom_id=3 ("Pay $199 Now") was caught and denied!
    mock_bridge.click_dom.assert_awaited_once_with(dom_id=2, selector="")
    mock_bridge.read_page_text.assert_awaited_once_with(800)
    assert len(confirmations) == 1
    assert "Pay $199 Now" in confirmations[0]

    # Physical OS mouse was NEVER moved or clicked!
    fake_mouse_backend.click.assert_not_called()
    fake_mouse_backend.move_to.assert_not_called()
