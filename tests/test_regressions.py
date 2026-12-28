"""Regression tests: each one fails on the code as released in v2.1.0."""

from __future__ import annotations

import asyncio
import json
import sys
import threading
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from PIL import Image

from aether_pilot import executor as executor_mod
from aether_pilot.accessibility import UIElement, UIElementSnapshot
from aether_pilot.actions import (
    AgentPlan,
    AskUserAction,
    BrowserClickAction,
    ClickAction,
    ClipboardAction,
    DoneAction,
    TypeAction,
)
from aether_pilot.agent import AetherAgent, AgentState, EventKind
from aether_pilot.android import AndroidInputBackend
from aether_pilot.browser_bridge import DOMSnapshot
from aether_pilot.config import AetherConfig, MCPServerConfig, ProviderName
from aether_pilot.executor import ActionExecutor, PyAutoGUIBackend, normalize_key_for_platform
from aether_pilot.mcp_client import MCPError, MCPManager
from aether_pilot.providers.anthropic_provider import AnthropicProvider
from aether_pilot.safety import RiskLevel, SafetyPolicy
from aether_pilot.screen import MonitorBounds, ScreenCapture
from aether_pilot.tts import JarvisSpeaker

MONITOR = MonitorBounds(0, 0, 1000, 1000)


class _Screen(ScreenCapture):
    def capture(self):
        return self.encode_image(Image.new("RGB", (100, 100)), MONITOR)


class _Provider:
    """Returns (or raises) scripted steps and records the goals it was given."""

    def __init__(self, *steps):
        self.steps = list(steps)
        self.goals: list[str] = []

    async def plan_step(self, goal, **_):
        self.goals.append(goal)
        step = self.steps.pop(0)
        if isinstance(step, Exception):
            raise step
        return AgentPlan(actions=step)

    async def aclose(self):
        pass


def _agent(provider, backend=None, bridge=None, **kw):
    cfg = AetherConfig(
        action_speed="fast",
        enable_accessibility_tree=False,
        enable_browser_bridge=bridge is not None,
        enable_ocr_context=False,
        enable_audit_log=False,
    )
    if backend is None:
        backend = MagicMock()
        backend.position.return_value = (0, 0)
    return AetherAgent(
        config=cfg,
        provider=provider,
        screen=_Screen(),
        executor=ActionExecutor(cfg, backend=backend),
        browser_bridge=bridge,
        **kw,
    )


# --- Safety -----------------------------------------------------------------


@pytest.mark.parametrize(
    "action",
    [
        ClickAction(x=1, y=1),
        BrowserClickAction(selector="#delete-account"),
        TypeAction(text="sudo rm notes.txt\n"),
        ClipboardAction(operation="paste", text="sudo rm notes.txt\n"),
    ],
)
def test_actions_that_used_to_skip_confirmation(action):
    assert SafetyPolicy().evaluate(action).level == RiskLevel.CONFIRM


@pytest.mark.parametrize("text", ["jadwal shutdown unit 3", "shutdown unit 3 besok", "kapal reboot"])
def test_prose_is_not_blocked(text):
    assert SafetyPolicy().evaluate(TypeAction(text=text)).level == RiskLevel.SAFE


@pytest.mark.parametrize(
    "text", ["shutdown /s /t 0", "sudo reboot", "shutdown -h now", "halt", "ls; poweroff", "rm -rf /"]
)
def test_power_and_wipe_commands_stay_blocked(text):
    assert SafetyPolicy().evaluate(TypeAction(text=text)).level == RiskLevel.BLOCKED
    paste = ClipboardAction(operation="paste", text=text)
    assert SafetyPolicy().evaluate(paste).level == RiskLevel.BLOCKED


def test_information_button_is_not_treated_as_format():
    assert SafetyPolicy().evaluate(ClickAction(x=1, y=1, label="Information")).level == RiskLevel.SAFE


def test_coordinate_click_uses_real_control_label():
    snap = UIElementSnapshot(
        elements=[
            UIElement(1, "listitem", "Row", 500, 500, 900, 200),
            UIElement(2, "button", "Delete", 500, 500, 100, 40),
        ]
    )
    action = ClickAction(x=510, y=505, label="OK")
    label = AetherAgent._resolve_ground_truth_label(action, snap, DOMSnapshot())
    assert label == "Delete"
    assert SafetyPolicy().evaluate(action, resolved_label=label).level == RiskLevel.CONFIRM


async def test_selector_click_checks_real_label_and_unknown_dom_id_is_refused():
    bridge = MagicMock()
    bridge.capture_dom_snapshot = AsyncMock(return_value=DOMSnapshot(url="https://x"))
    bridge.describe_selector = AsyncMock(return_value="Hapus akun")
    bridge.click_dom = AsyncMock(return_value="clicked")
    asked: list[str] = []

    async def deny(_action, reason):
        asked.append(reason)
        return False

    plan = [
        BrowserClickAction(selector="#x", label="Next"),
        BrowserClickAction(dom_id=9, label="Next"),
        DoneAction(),
    ]
    await _agent(_Provider(plan), bridge=bridge, on_confirm=deny).run("go")
    assert len(asked) == 1 and "Hapus akun" in asked[0]
    bridge.click_dom.assert_not_awaited()


# --- Agent loop -------------------------------------------------------------


async def test_resume_from_ui_thread_wakes_paused_agent():
    paused = threading.Event()
    agent = _agent(_Provider([DoneAction(summary="ok")]))
    begin = agent._begin_run

    async def begin_then_pause(goal):
        goal = await begin(goal)
        agent.pause()
        paused.set()
        return goal

    agent._begin_run = begin_then_pause  # type: ignore[method-assign]
    result: list[str] = []
    # A private, otherwise idle loop: nothing but resume() may wake it
    worker = threading.Thread(target=lambda: result.append(asyncio.run(agent.run("go"))), daemon=True)
    worker.start()
    await asyncio.to_thread(paused.wait, 5)
    await asyncio.sleep(0.4)
    await asyncio.to_thread(agent.resume)
    await asyncio.to_thread(worker.join, 5)
    assert result == ["ok"]


async def test_clicking_allow_is_not_a_mouse_takeover():
    backend = MagicMock()
    backend.position.return_value = (0, 0)

    async def allow(_action, _reason):
        backend.position.return_value = (900, 900)  # user moved to the Allow button
        return True

    events = []
    plan = [ClickAction(x=1, y=1, label="Next"), ClickAction(x=2, y=2, label="Send"), DoneAction()]
    agent = _agent(_Provider(plan), backend, on_confirm=allow, on_event=events.append)
    await asyncio.wait_for(agent.run("go"), 5)
    assert backend.click.call_count == 2
    assert AgentState.PAUSED not in [e.state for e in events if e.kind == EventKind.STATE]


async def test_answer_to_ask_user_keeps_original_goal():
    provider = _Provider([AskUserAction(question="Which file?")], [DoneAction()], [DoneAction()])
    agent = _agent(provider)
    await agent.run("Email the report")
    await agent.run("Q3.pdf")
    assert all(s in provider.goals[1] for s in ("Email the report", "Which file?", "Q3.pdf"))
    await agent.run("Something new")
    assert provider.goals[2] == "Something new"


async def test_one_malformed_plan_does_not_kill_the_task():
    assert await _agent(_Provider(ValueError("bad"), [DoneAction(summary="ok")])).run("go") == "ok"
    with pytest.raises(ValueError):
        await _agent(_Provider(*[ValueError("bad")] * 3)).run("go")


# --- Input ------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "vertical"), [("win32", -500), ("linux", -5), ("darwin", -25)]
)
def test_scroll_units_per_platform(monkeypatch, platform, vertical):
    monkeypatch.setattr(sys, "platform", platform)
    backend = PyAutoGUIBackend.__new__(PyAutoGUIBackend)
    backend._pg = MagicMock()
    backend.scroll("down", 500, None, None)
    backend._pg.scroll.assert_called_once_with(vertical)
    backend.scroll("right", 500, None, None)
    if platform == "win32":
        backend._pg.hold.assert_called_once_with("shift")
        backend._pg.hscroll.assert_not_called()
    else:
        backend._pg.hscroll.assert_called_once()


def test_key_aliases(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert normalize_key_for_platform("Control") == "ctrl"
    assert normalize_key_for_platform("ArrowDown") == "down"


def test_failed_clipboard_copy_never_pastes_stale_content():
    backend = MagicMock()
    backend.position.return_value = (0, 0)
    backend.set_clipboard.return_value = False
    ActionExecutor(AetherConfig(), backend=backend).execute(
        ClipboardAction(operation="paste", text="halo"), MONITOR
    )
    backend.hotkey.assert_not_called()
    assert backend.write.call_args.args == ("halo",)


def test_qt_clipboard_is_not_used_off_the_gui_thread(monkeypatch):
    qt = MagicMock()
    monkeypatch.setitem(sys.modules, "PySide6.QtGui", qt)
    monkeypatch.setitem(sys.modules, "pyperclip", MagicMock())
    monkeypatch.setattr(executor_mod.subprocess, "run", MagicMock(return_value=MagicMock(returncode=0)))
    out: list[bool] = []
    t = threading.Thread(target=lambda: out.append(executor_mod.copy_text_to_clipboard("x")))
    t.start()
    t.join()
    assert out == [True]
    qt.QGuiApplication.clipboard.assert_not_called()


def test_android_clear_before_does_not_crash():
    with patch("subprocess.run", return_value=MagicMock(returncode=0, stderr="")) as run:
        ActionExecutor(AetherConfig(), backend=AndroidInputBackend()).execute(
            TypeAction(text="hi", clear_before=True), MONITOR
        )
    assert run.call_args_list[-1].args[0][-2:] == ["text", "hi"]


def test_windows_tts_text_cannot_escape_the_script(monkeypatch):
    monkeypatch.setattr("aether_pilot.tts.sys.platform", "win32")
    monkeypatch.setattr("aether_pilot.tts.os", MagicMock(name="os"))
    monkeypatch.setattr("aether_pilot.tts.os.name", "nt")
    monkeypatch.setattr("aether_pilot.tts.shutil.which", lambda _: "powershell")
    cmd = JarvisSpeaker._build_system_command("x\u2019); Start-Process calc; (\u2018")
    assert cmd is not None and "Start-Process" not in cmd[-1]


# --- Config, providers, MCP, installers -------------------------------------


def test_provider_env_override_does_not_keep_other_providers_model(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AETHER_MODEL", raising=False)
    monkeypatch.setenv("AETHER_PROVIDER", "openai")
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"provider": "gemini", "model": "gemini-3.8-flash"}))
    cfg = AetherConfig.load(path, load_env=False)
    assert cfg.provider == ProviderName.OPENAI and cfg.model.startswith("gpt-")


def test_retired_saved_model_is_replaced(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("AETHER_MODEL", raising=False)
    monkeypatch.delenv("AETHER_PROVIDER", raising=False)
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"provider": "anthropic", "model": "claude-sonnet-4-5"}))
    assert AetherConfig.load(path, load_env=False).model == "claude-sonnet-5-6"


async def test_anthropic_request_omits_temperature():
    sent = {}

    def handler(request: httpx.Request) -> httpx.Response:
        sent.update(json.loads(request.content))
        return httpx.Response(200, json={"content": [{"type": "text", "text": '{"actions": []}'}]})

    provider = AnthropicProvider(api_key="k", model="m")
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    await provider.plan_step("g", _Screen().capture(), [])
    await provider.aclose()
    assert "temperature" not in sent


_MCP_SERVER = """
import json, sys
sys.stderr.write("x" * 300000); sys.stderr.flush()
for line in sys.stdin:
    m = json.loads(line)
    if "id" in m:
        print(json.dumps({"id": m["id"], "result": {"tools": [{"name": "t"}]}}), flush=True)
"""


async def test_broken_mcp_server_does_not_disable_others_and_stderr_does_not_stall():
    mgr = MCPManager(
        [
            MCPServerConfig(name="bad", command="no-such-binary-xyz"),
            MCPServerConfig(name="good", command=sys.executable, args=["-c", _MCP_SERVER]),
        ]
    )
    with pytest.raises(MCPError, match="bad"):
        await asyncio.wait_for(mgr.start_all(), 10)
    assert "good" in mgr.format_tools_prompt()
    await mgr.close_all()


def test_powershell_installer_is_ascii():
    # Windows PowerShell 5.1 reads BOM-less files as ANSI, where an em dash ends a string
    text = (Path(__file__).resolve().parent.parent / "install.ps1").read_bytes()
    assert text.isascii()


def test_repo_does_not_shadow_pypi_packaging():
    # A top-level `packaging/` directory hides the PyPI module PyInstaller imports
    assert not (Path(__file__).resolve().parent.parent / "packaging").exists()
