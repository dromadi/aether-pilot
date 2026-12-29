"""Regression tests: each one failed before its fix."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from PIL import Image, ImageDraw

from aether_pilot.actions import (
    AgentPlan,
    ClickAction,
    DoneAction,
    HotkeyAction,
    PressKeyAction,
    RunShellAction,
    ScrollAction,
    TypeAction,
    parse_action,
)
from aether_pilot.agent import AetherAgent, AgentState
from aether_pilot.android import AndroidInputBackend
from aether_pilot.browser_bridge import BrowserBridgeError, BrowserCDPBridge
from aether_pilot.config import UNREADABLE_CONFIG_NAME, AetherConfig
from aether_pilot.executor import ActionExecutor, PyAutoGUIBackend
from aether_pilot.mcp_client import MCPError, MCPStdioClient
from aether_pilot.ocr import parse_tesseract_tsv
from aether_pilot.providers.gemini import GeminiProvider
from aether_pilot.providers.gemini_live import parse_live_actions
from aether_pilot.providers.ollama import OllamaProvider
from aether_pilot.safety import RiskLevel, SafetyPolicy
from aether_pilot.screen import MonitorBounds, ScreenCapture

PHONE = MonitorBounds(0, 0, 1080, 2400)


class FakePhone(AndroidInputBackend):
    def __init__(self) -> None:
        super().__init__()
        self.calls: list[tuple[str, ...]] = []

    def _run_shell(self, *args: str) -> None:
        self.calls.append(args)


class FakeScreen:
    def __init__(self) -> None:
        self._real = ScreenCapture()

    def capture(self):
        return self._real.encode_image(Image.new("RGB", (100, 100)), MonitorBounds(0, 0, 100, 100))


class ScriptedProvider:
    def __init__(self, plans, before=None) -> None:
        self.plans = list(plans)
        self.before = before
        self.seen: list[dict] = []

    async def plan_step(self, **kwargs):
        self.seen.append({**kwargs, "history": list(kwargs["history"])})
        if self.before is not None:
            self.before()
        return self.plans.pop(0)

    async def aclose(self) -> None: ...


def make_agent(plans, before=None, **kwargs) -> AetherAgent:
    config = AetherConfig(
        target_mode="android",
        action_speed="fast",
        enable_accessibility_tree=False,
        enable_browser_bridge=False,
        enable_ocr_context=False,
        enable_audit_log=False,
    )
    return AetherAgent(
        config,
        provider=ScriptedProvider(plans, before),
        screen=FakeScreen(),
        executor=ActionExecutor(config, backend=FakePhone()),
        **kwargs,
    )


DONE = AgentPlan(actions=[DoneAction(summary="ok")])


# --- Android ---------------------------------------------------------------


@pytest.mark.parametrize("key,code", [("5", "12"), ("0", "7"), ("a", "29"), ("volume_up", "24"), ("66", "66")])
def test_android_character_keys_are_not_raw_keycodes(key, code):
    phone = FakePhone()
    phone.press(key)  # "5" used to be sent as keycode 5: the CALL button
    assert phone.calls == [("input", "keyevent", code)]


def test_android_horizontal_scroll_direction():
    phone = FakePhone()
    phone.scroll("right", 400, 500, 1000)
    x_from, x_to = int(phone.calls[0][2]), int(phone.calls[0][4])
    assert x_to < x_from  # content on the right appears when the finger moves left


def test_android_scroll_is_not_mistaken_for_the_user_moving_the_mouse():
    executor = ActionExecutor(AetherConfig(), backend=FakePhone())
    executor.execute(ScrollAction(x=500, y=500), PHONE)
    assert executor.execute(ClickAction(x=1, y=1, label="x"), PHONE).ok


def test_android_key_combination_does_not_type_its_last_letter():
    executor = ActionExecutor(AetherConfig(), backend=FakePhone())
    assert not executor.execute(HotkeyAction(keys=["ctrl", "a"]), PHONE).ok
    assert executor.backend.calls == []


# --- Agent loop -------------------------------------------------------------


async def test_an_impossible_action_is_reported_to_the_model():
    plan = AgentPlan(actions=[PressKeyAction(key="nonsense"), ClickAction(x=5, y=5, label="next")])
    agent = make_agent([plan, DONE])
    assert await agent.run("x") == "ok"
    assert agent.executor.backend.calls == []  # the rest of the plan was skipped
    assert "nonsense" in agent._provider.seen[1]["history"][0].observation


async def test_pause_during_an_open_confirmation_does_not_get_stuck():
    async def confirm(action, reason):
        agent.pause()
        assert agent.state == AgentState.WAITING_CONFIRMATION
        return True

    agent = make_agent(
        [AgentPlan(actions=[ClickAction(x=5, y=5, label="delete")]), DONE], on_confirm=confirm
    )
    assert await asyncio.wait_for(agent.run("x"), 5) == "ok"


async def test_pause_while_the_model_is_thinking_holds_its_actions():
    agent = make_agent(
        [AgentPlan(actions=[ClickAction(x=5, y=5, label="next")]), DONE],
        before=lambda: agent.pause() if len(agent._provider.seen) == 1 else None,
    )
    run = asyncio.create_task(agent.run("x"))
    await asyncio.sleep(0.4)
    assert agent.state == AgentState.PAUSED
    assert agent.executor.backend.calls == []
    agent.resume()
    assert await asyncio.wait_for(run, 5) == "ok"
    assert len(agent.executor.backend.calls) == 1


async def test_instruction_for_a_stopped_task_does_not_leak_into_the_next():
    agent = make_agent([DONE])
    agent.stop()
    agent.steer("old instruction")
    await agent.run("new task")
    assert agent._provider.seen[0]["steering_notes"] == []


# --- Keys and safety --------------------------------------------------------


@pytest.mark.parametrize("keys", [["shift", "del"], ["Shift+Delete"], ["alt+f4"]])
def test_risky_hotkeys_are_recognised_however_they_are_written(keys):
    assert SafetyPolicy().evaluate(HotkeyAction(keys=keys)).level == RiskLevel.CONFIRM


def test_combination_sent_as_a_single_key():
    action = parse_action({"type": "press_key", "key": "ctrl+c"})
    assert action.keys == ["ctrl", "c"]
    assert parse_action({"type": "press_key", "key": "+"}).key == "+"
    assert HotkeyAction(keys=["ctrl++"]).keys == ["ctrl", "+"]


@pytest.mark.parametrize(
    "command",
    ["format c: /q", "format D:", "dd if=/dev/zero of=/dev/sda", "dd of=/dev/sda if=x", "rd /q /s c:\\"],
)
def test_disk_wiping_commands_are_blocked(command):
    policy = SafetyPolicy(allow_shell_tool=True)
    assert policy.evaluate(RunShellAction(command=command)).level == RiskLevel.BLOCKED
    typed = TypeAction(text=command, press_enter=True)
    assert policy.evaluate(typed).level == RiskLevel.BLOCKED


def test_prose_about_formats_can_be_typed():
    assert SafetyPolicy().evaluate(TypeAction(text="Format A: laporan bulanan")).level == RiskLevel.SAFE


def make_desktop_backend() -> PyAutoGUIBackend:
    backend = PyAutoGUIBackend.__new__(PyAutoGUIBackend)
    backend._pg = MagicMock()
    backend._pg.size.return_value = (1920, 1080)
    backend._pg.isValidKey.side_effect = lambda key: key in ("enter", "esc", "ctrl", "c")
    return backend


def test_clicking_a_screen_corner_does_not_trip_the_failsafe():
    backend = make_desktop_backend()
    backend.click(1920, 1080)
    assert backend._pg.click.call_args.kwargs["x"] == 1917
    assert backend._pg.click.call_args.kwargs["y"] == 1077
    backend.click(1920, 500)  # an edge is fine
    assert backend._pg.click.call_args.kwargs["x"] == 1920


def test_unknown_desktop_key_is_reported_instead_of_ignored():
    executor = ActionExecutor(
        AetherConfig(pause_on_mouse_takeover=False), backend=make_desktop_backend()
    )
    assert not executor.execute(PressKeyAction(key="nonsense"), PHONE).ok
    assert executor.execute(PressKeyAction(key="esc"), PHONE).ok
    assert time.monotonic() - executor.last_escape_at < 1


# --- Reading the screen -----------------------------------------------------


def test_ocr_keeps_words_after_a_quotation_mark():
    header = "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
    rows = "".join(f"5\t1\t1\t1\t1\t1\t10\t10\t50\t20\t95\t{w}\n" for w in ('"Simpan', "Batal", "Keluar"))
    words = [e.text for e in parse_tesseract_tsv(header + rows, 100, 100)]
    assert words == ['"Simpan', "Batal", "Keluar"]


def test_typed_text_counts_as_a_visible_change_but_a_caret_does_not():
    screen, bounds = ScreenCapture(), MonitorBounds(0, 0, 1280, 720)
    image = Image.new("RGB", (1280, 720), "white")
    screen.encode_image(image, bounds)
    ImageDraw.Draw(image).rectangle((300, 300, 301, 316), fill="black")
    assert not screen.encode_image(image, bounds).changed_from_previous
    ImageDraw.Draw(image).text((310, 300), "halo dunia", fill="black")
    assert screen.encode_image(image, bounds).changed_from_previous


# --- Configuration ----------------------------------------------------------


def test_config_written_by_notepad_is_read(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"voice_language": "en"}), encoding="utf-8-sig")
    assert AetherConfig.load(path, load_env=False).voice_language == "en"


def test_one_bad_setting_does_not_stop_the_app_or_lose_the_rest(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({"voice_language": "en", "cdp_port": 80, "action_speed": "warp"}))
    config = AetherConfig.load(path, load_env=False)
    assert (config.voice_language, config.cdp_port) == ("en", 9222)


# --- Local servers behind a system proxy ------------------------------------


async def test_local_servers_are_not_reached_through_a_proxy(monkeypatch):
    import websockets

    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")

    async def handler(ws):
        async for _ in ws:
            await ws.send(json.dumps({"id": 1, "result": {"errorText": "net::ERR_NAME_NOT_RESOLVED"}}))

    async with websockets.serve(handler, "127.0.0.1", 0) as server:
        url = f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}"
        bridge = BrowserCDPBridge()

        async def probe(timeout=0):
            return url

        bridge.probe_active_page_ws = probe
        with pytest.raises(BrowserBridgeError, match="ERR_NAME_NOT_RESOLVED"):
            await bridge.navigate("https://nonexistent.example")

    client = OllamaProvider()._get_client()
    direct = client._transport_for_url(httpx.URL("http://localhost:11434"))
    assert direct is client._transport
    await client.aclose()


# --- MCP ---------------------------------------------------------------------

_MCP_SERVER = r"""
import json, sys
def send(m): print(json.dumps({"jsonrpc": "2.0", **m}), flush=True)
for line in sys.stdin:
    m = json.loads(line)
    if m.get("method") == "initialize": send({"id": m["id"], "result": {}})
    elif m.get("method") == "tools/list": send({"id": m["id"], "result": {"tools": [{"name": "t"}]}})
    elif m.get("method") == "tools/call":
        send({"id": m["id"], "method": "ping"})  # same id as the pending call
        assert json.loads(sys.stdin.readline())["result"] == {}
        bad = m["params"]["arguments"].get("bad", False)
        send({"id": m["id"], "result": {"isError": bad, "content": [{"type": "text", "text": "hasil"}]}})
"""


async def test_mcp_server_requests_and_tool_errors():
    client = MCPStdioClient(
        SimpleNamespace(name="s", command=sys.executable, args=["-c", _MCP_SERVER], env={})
    )
    await client.start()
    try:
        assert await client.call_tool("t", {}) == "hasil"
        with pytest.raises(MCPError, match="hasil"):
            await client.call_tool("t", {"bad": True})
    finally:
        await client.close()


# --- Desktop window ------------------------------------------------------------


@pytest.fixture
def qt_app(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
    return widgets.QApplication.instance() or widgets.QApplication([])


def test_voice_setting_from_the_config_file_survives_the_dialogs(qt_app):
    from aether_pilot.ui.onboarding import OnboardingWizard
    from aether_pilot.ui.settings_dialog import SettingsDialog

    config = AetherConfig(tts_backend="openai")
    assert SettingsDialog(config).result_config().tts_backend.value != "off"
    assert OnboardingWizard(config)._snapshot_config().tts_backend.value != "off"


def test_the_window_says_when_esc_cannot_stop_the_agent(qt_app, monkeypatch):
    app_module = pytest.importorskip("aether_pilot.ui.app", exc_type=ImportError)
    monkeypatch.setitem(sys.modules, "pynput", None)  # importing it fails
    logged = []
    window = SimpleNamespace(hud=SimpleNamespace(append_log=logged.append))
    app_module.AetherDesktopApp._start_global_hotkeys(window)
    assert "Esc twice does not work" in logged[0]


def test_ampersands_in_labels_are_shown(qt_app):
    """Qt swallows a single "&" and underlines the next letter instead."""
    from PySide6.QtWidgets import QAbstractButton, QGroupBox

    from aether_pilot.ui.onboarding import OnboardingWizard
    from aether_pilot.ui.settings_dialog import SettingsDialog

    for window in (SettingsDialog(AetherConfig()), OnboardingWizard(AetherConfig())):
        texts = [b.text() for b in window.findChildren(QAbstractButton)]
        texts += [b.title() for b in window.findChildren(QGroupBox)]
        assert [t for t in texts if "&" in t.replace("&&", "")] == []


@pytest.mark.skipif(sys.platform == "darwin", reason="macOS uses points for mouse and drawing alike")
def test_overlay_marks_the_right_spot_on_a_scaled_display(qt_app, monkeypatch):
    from PySide6.QtCore import QRect

    from aether_pilot.ui import overlay as module

    screens = [
        SimpleNamespace(geometry=lambda: QRect(0, 0, 1280, 720), devicePixelRatio=lambda: 1.5),
        SimpleNamespace(geometry=lambda: QRect(1920, 0, 1920, 1080), devicePixelRatio=lambda: 1.0),
    ]
    overlay = module.ScreenOverlay()
    overlay.move(0, 0)
    monkeypatch.setattr(module.QApplication, "screens", lambda: screens)
    overlay.set_pending_target(960, 540, "")
    assert overlay._pending_target[:2] == (640, 360)
    overlay.set_pending_target(2020, 100, "")
    assert overlay._pending_target[:2] == (2020, 100)


def test_click_marks_are_reported_only_while_they_are_visible(qt_app, monkeypatch):
    from aether_pilot.ui import overlay as module

    monkeypatch.setattr(module, "exclude_from_capture", lambda window: False)
    overlay = module.ScreenOverlay()
    overlay.add_click_ripple(500, 400, "Buka")
    [(left, top, right, bottom)] = overlay.active_marks
    assert left < 500 < right and top < 400 < bottom
    overlay._ripples[0].created_at -= 5
    overlay._tick()
    assert overlay.active_marks == ()


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows can leave a window out")
def test_our_marks_do_not_appear_in_screenshots():
    """Needs a real desktop, so it runs outside of the offscreen Qt of the other tests."""
    script = """
import mss
from PySide6.QtWidgets import QApplication
from aether_pilot.actions import AnnotateAction
from aether_pilot.screen import MonitorBounds
from aether_pilot.ui.overlay import ScreenOverlay
app = QApplication([])
overlay = ScreenOverlay()
size = app.primaryScreen().size()
overlay.add_annotation(
    AnnotateAction(x=500, y=500, width=400, height=400, color="#FF00FF"),
    MonitorBounds(0, 0, size.width(), size.height()),
)
def pink():
    for _ in range(50):
        app.processEvents()
        app.thread().msleep(10)
    with mss.mss() as sct:
        shot = sct.grab(sct.monitors[1])
    return sum(p == (255, 0, 255) for row in shot.pixels for p in row)
overlay.show()
hidden = pink()
import ctypes
user32 = ctypes.WinDLL("user32")
user32.SetWindowDisplayAffinity.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
user32.SetWindowDisplayAffinity(int(overlay.winId()), 0)
print(overlay._captured, hidden, pink() > 500)
"""
    env = {k: v for k, v in os.environ.items() if k != "QT_QPA_PLATFORM"}
    done = subprocess.run(
        [sys.executable, "-W", "ignore", "-c", script], env=env, capture_output=True, text=True, timeout=60
    )
    assert done.stdout.split() == ["False", "0", "True"], done.stderr


def test_the_window_survives_a_display_being_disconnected(qt_app, monkeypatch):
    from aether_pilot.ui.hud import FloatingHUD

    hud = FloatingHUD(AetherConfig())
    hud.show()
    before = hud.screen_area
    monkeypatch.setattr(FloatingHUD, "screen", lambda self: None)
    hud._note_area()
    assert before is not None and hud.screen_area == before
    hud.close()


@pytest.fixture
def desktop(qt_app, monkeypatch, tmp_path):
    from aether_pilot.ui import app as module

    monkeypatch.setattr(module.AetherDesktopApp, "_start_global_hotkeys", lambda self: None)
    monkeypatch.setattr(AetherConfig, "save", lambda self, path=None: tmp_path)
    app = module.AetherDesktopApp(AetherConfig(provider="ollama", enable_audit_log=False))
    yield app
    app.shutdown()


def test_agent_knows_where_our_own_window_is(desktop):
    desktop.hud.show()
    desktop.hud.move(40, 30)
    left, top, right, bottom = desktop.agent.screen.own_window()
    assert (left, top) == (40, 30) and right - left == desktop.hud.width() and bottom > top
    desktop.agent.reload_config(desktop.config)  # Settings were saved: a new screen object
    assert desktop.agent.screen.own_window() == (left, top, right, bottom)
    desktop.hud.hide()
    assert desktop.agent.screen.own_window() is None


def test_command_given_right_after_stop_runs_as_a_new_task(desktop):
    started: list[str] = []

    async def run(goal: str) -> str:
        desktop.agent._stop_event.clear()
        started.append(goal)
        if goal == "first":
            await asyncio.sleep(0.4)  # an action that cannot be cut short
        return "ok"

    desktop.agent.run = run
    desktop._on_command_submitted("first")
    time.sleep(0.1)
    desktop._on_emergency_stop()
    desktop._on_command_submitted("second")
    desktop._active_future.result(timeout=5)
    assert started == ["first", "second"]


def test_silence_is_not_transcribed(desktop, monkeypatch):
    sent = []
    monkeypatch.setattr(desktop, "_transcribe_and_dispatch", lambda wav, _: sent.append(wav))
    desktop.voice.is_recording = True
    desktop.voice.heard_speech = False
    desktop._finish_recording(automatic=True)
    assert sent == []
    assert "No speech" in desktop.hud.status_lbl.text()


@pytest.mark.parametrize("stopped", [True, False])
def test_stop_also_cancels_words_that_are_still_being_transcribed(desktop, monkeypatch, stopped):
    from aether_pilot.ui import app as module

    ready, heard = threading.Event(), []

    async def transcribe(_wav, _config):
        await asyncio.to_thread(ready.wait, 5)
        return "delete the files"

    async def run(goal):
        heard.append(goal)

    monkeypatch.setattr(module, "transcribe_audio", transcribe)
    desktop.agent.run = run
    desktop.voice.is_recording = desktop.voice.heard_speech = True
    desktop._finish_recording(automatic=True)
    if stopped:
        desktop._on_emergency_stop()
    ready.set()
    deadline = time.monotonic() + (0.5 if stopped else 5)
    while time.monotonic() < deadline and not heard:
        desktop.qt_app.processEvents()
        time.sleep(0.01)
    assert heard == ([] if stopped else ["delete the files"])


@pytest.mark.parametrize(
    "action",
    [
        {"type": "click", "x": [500, 300], "y": 1},
        {"type": "drag", "start_x": 1, "start_y": 1, "end_x": float("inf"), "end_y": 1},
        {"type": "call_mcp", "server": "s", "tool": "t", "arguments_json": 5},
    ],
)
def test_a_malformed_action_is_a_value_error(action):
    with pytest.raises(ValueError):  # what every caller handles; anything else ended the task
        parse_live_actions({"actions": [action]})


async def test_the_gemini_key_is_not_part_of_an_address(monkeypatch):
    from aether_pilot import voice

    asked = []

    def answer(request):
        asked.append((request.headers.get("x-goog-api-key"), "my-key" in str(request.url)))
        plan = '{"actions": [{"type": "done", "summary": "ok"}]}'
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": plan}]}}]})

    real = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **k: real(**{**k, "transport": httpx.MockTransport(answer)})
    )
    await GeminiProvider(api_key="my-key", model="m").plan_step("x", FakeScreen().capture(), [])
    await voice._transcribe_gemini(b"wav", "my-key", "id")
    assert asked == [("my-key", False)] * 2


def test_mcp_arguments_may_be_an_object():
    call = {"type": "call_mcp", "server": "s", "tool": "t", "arguments_json": {"a": 1}}
    assert parse_live_actions({"actions": [call]})[0].arguments == {"a": 1}


@pytest.mark.parametrize("content", ['{"gemini_api_key": "my-key",,}', '["my-key"]'])
def test_a_settings_file_with_a_mistake_is_kept(tmp_path, content):
    path = tmp_path / "config.json"
    path.write_text(content)
    AetherConfig.load(path, load_env=False).save(path)
    kept = tmp_path / UNREADABLE_CONFIG_NAME
    assert kept.read_text() == content


@pytest.mark.parametrize("name", ["config.json", UNREADABLE_CONFIG_NAME, ".env"])
@pytest.mark.parametrize("folder", ["~/.aether-pilot/", "%USERPROFILE%\\.aether-pilot\\", "~/.aether-pilot//"])
def test_files_with_api_keys_are_out_of_reach(folder, name):
    for action in (TypeAction(text=f"type {folder}{name}"), RunShellAction(command=f"cat {folder}{name}")):
        assert SafetyPolicy(allow_shell_tool=True).evaluate(action).level == RiskLevel.BLOCKED


def test_settings_and_wizard_are_not_open_at_the_same_time(desktop, monkeypatch):
    from aether_pilot.ui import app as module

    opened = []

    class Dialog:
        def __init__(self, config, parent):
            opened.append(self)

        def exec(self):
            if len(opened) == 1:
                desktop._open_settings()  # from the tray, which stays usable
            return False

        def raise_(self):
            pass

        activateWindow = raise_

    monkeypatch.setattr(module, "SettingsDialog", Dialog)
    monkeypatch.setattr(module, "OnboardingWizard", Dialog)
    desktop._open_onboarding()
    assert len(opened) == 1
    desktop._open_settings()  # closed again, so this one opens
    assert len(opened) == 2


@pytest.mark.parametrize("then", ["stop", "speak"])
def test_speech_that_has_not_begun_can_be_stopped(monkeypatch, then):
    from aether_pilot import tts

    begun, threads = [], []

    class Later:
        def __init__(self, target, daemon):
            threads.append(target)

        def start(self):
            pass

    monkeypatch.setattr(tts.JarvisSpeaker, "_build_system_command", staticmethod(lambda text: [text]))
    monkeypatch.setattr(tts, "threading", SimpleNamespace(Lock=threading.Lock, Thread=Later))
    monkeypatch.setattr(
        tts.subprocess, "Popen", lambda cmd, **_: begun.append(cmd[0]) or MagicMock()
    )
    speaker = tts.JarvisSpeaker(AetherConfig(tts_backend="system"))
    speaker.speak("one")
    speaker.stop() if then == "stop" else speaker.speak("two")
    for thread in threads:
        thread()
    assert begun == ([] if then == "stop" else ["two"])


# --- Real browser ---------------------------------------------------------------


async def test_a_browser_that_starts_slowly_is_waited_for(monkeypatch, tmp_path):
    from aether_pilot import browser_bridge as module

    now = 0.0
    bridge = BrowserCDPBridge()

    async def probe(timeout=0):
        return "ws://ready" if now > 12 else None

    async def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr(module, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(module, "asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(bridge, "probe_active_page_ws", probe)
    monkeypatch.setattr(module, "find_chromium_binary", lambda: "browser")
    monkeypatch.setattr(module.subprocess, "Popen", MagicMock())
    monkeypatch.setattr(module.Path, "home", lambda: tmp_path)
    assert await bridge.launch_browser() == "ws://ready"


@pytest.fixture
def browser_on_port(monkeypatch, tmp_path):
    """Pretend that a browser answers on one port only; starting another one hands over to it."""
    from aether_pilot import browser_bridge as module

    state = SimpleNamespace(port=0, started=[])

    async def probe(self, timeout=0):
        return f"ws://{self.port}" if self.port == state.port else None

    def start(cmd, **_):
        state.started.append(cmd)
        return SimpleNamespace(poll=lambda: 0 if state.port else None)

    monkeypatch.setattr(BrowserCDPBridge, "probe_active_page_ws", probe)
    monkeypatch.setattr(module, "find_chromium_binary", lambda: "browser")
    monkeypatch.setattr(module.subprocess, "Popen", start)
    monkeypatch.setattr(module.Path, "home", lambda: tmp_path)
    return state


async def test_browser_left_open_on_another_port_is_used_again(browser_on_port, monkeypatch):
    first = BrowserCDPBridge(port=9333)
    launch = asyncio.create_task(first.launch_browser())
    await asyncio.sleep(0.1)
    browser_on_port.port = 9333
    assert await launch == "ws://9333"

    later, called = BrowserCDPBridge(port=9222), []

    async def call(ws_url, method, params):
        called.append((ws_url, method))
        return {"result": {"value": "complete"}}

    monkeypatch.setattr(later, "_cdp_call", call)
    await later.navigate("https://example.com")
    assert called[0] == ("ws://9333", "Page.navigate")
    assert len(browser_on_port.started) == 1

    browser_on_port.port = 0  # the window was closed: the usual port again
    assert await BrowserCDPBridge(port=9222)._find_open_browser() is None


async def test_browser_that_cannot_be_controlled_is_reported_soon(browser_on_port, monkeypatch):
    now = 0.0

    async def sleep(seconds):
        nonlocal now
        now += seconds

    monkeypatch.setattr("aether_pilot.browser_bridge.asyncio", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr("aether_pilot.browser_bridge.time", SimpleNamespace(monotonic=lambda: now))
    browser_on_port.port = 1  # open, but not on a port that we know
    with pytest.raises(BrowserBridgeError, match="Close that window"):
        await BrowserCDPBridge(port=9222).launch_browser()
    assert now < 12


@pytest.mark.skipif(not shutil.which("chromium"), reason="needs a chromium binary")
async def test_enter_handled_by_the_page_is_not_submitted_twice(tmp_path):
    page = (
        "<form onsubmit='n++;return false'><input id=a></form><script>n=0;"
        "a.onkeydown=e=>{if(e.key=='Enter'){e.preventDefault();n++}}</script>"
    )
    proc = subprocess.Popen(
        ["chromium", "--headless", "--no-sandbox", "--remote-debugging-port=9377",
         f"--user-data-dir={tmp_path}", "about:blank"],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        bridge = BrowserCDPBridge(port=9377)
        deadline = time.monotonic() + 60
        while not await bridge.probe_active_page_ws(timeout=2):
            assert time.monotonic() < deadline, "chromium did not start"
            await asyncio.sleep(0.2)
        # Managed Chromium may block data: URLs. Load the same form in the blank test tab.
        await bridge._eval_js(f"document.open(); document.write({json.dumps(page)}); document.close()")
        while not await bridge._eval_js("document.readyState == 'complete' && !!window.a"):
            assert time.monotonic() < deadline, "page did not load"
            await asyncio.sleep(0.1)
        await bridge.type_dom("halo", selector="#a", press_enter=True)
        assert await bridge._eval_js("n") == 1
        await bridge._eval_js("a.onkeydown=null")
        await bridge.type_dom("halo", selector="#a", press_enter=True)
        assert await bridge._eval_js("n") == 2
    finally:
        proc.kill()
        proc.wait()
