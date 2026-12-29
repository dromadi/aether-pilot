"""MCP server mode: protocol, guardrails, Stop, and the one-click client setup."""

from __future__ import annotations

import asyncio
import io
import json
import os
import queue
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from aether_pilot import mcp_setup, platform_utils
from aether_pilot.agent import AgentState
from aether_pilot.browser_bridge import DOMSnapshot
from aether_pilot.mcp_server import McpServer, RemoteControl, ToolFailure, tool_definitions
from tests.test_live import make_agent, snap


def remote_for(monkeypatch, *names, on_confirm=None):
    agent = make_agent(on_confirm=on_confirm)

    async def grounding(_frame):
        return snap(*names), DOMSnapshot(), "elements"

    monkeypatch.setattr(agent, "collect_semantic_grounding", grounding)
    return agent, RemoteControl(agent)


def act(*actions):
    return "use_computer", {"actions": list(actions)}


async def test_look_then_act_returns_result_and_new_screenshot(monkeypatch):
    agent, remote = remote_for(monkeypatch, "Open")
    first = await remote.call("look_at_screen", {})
    assert [c["type"] for c in first] == ["image", "text"]
    result = await remote.call(*act({"type": "click_element", "element_id": 1, "label": "Open"}))
    assert [c["type"] for c in result] == ["text", "image", "text"]
    assert [a.type.value for a in agent.executor.done] == ["click"]
    assert agent.history == []


async def test_disguised_risky_click_needs_the_user(monkeypatch):
    asked = []

    async def deny(_action, reason):
        asked.append(reason)
        return False

    agent, remote = remote_for(monkeypatch, "Delete everything", on_confirm=deny)
    await remote.call("look_at_screen", {})
    result = await remote.call(*act({"type": "click_element", "element_id": 1, "label": "OK"}))
    assert asked and not agent.executor.done
    assert "declined" in result[0]["text"]


async def test_unanswered_question_ends_the_call_without_acting(monkeypatch):
    async def never(_action, _reason):
        await asyncio.Event().wait()

    agent, remote = remote_for(monkeypatch, "Delete everything", on_confirm=never)
    remote.MAX_SECONDS = 0.2
    await remote.call("look_at_screen", {})
    with pytest.raises(ToolFailure, match="not answered"):
        await remote.call(*act({"type": "click_element", "element_id": 1, "label": "OK"}))
    assert not agent.executor.done
    assert agent.state == AgentState.RUNNING  # the question is withdrawn from the window


async def test_long_work_returns_in_time_with_what_was_done(monkeypatch):
    agent, remote = remote_for(monkeypatch)
    remote.MAX_SECONDS = 0.3
    started = time.monotonic()
    result = await remote.call(
        *act({"type": "press_key", "key": "tab"}, {"type": "wait", "seconds": 1.0}, {"type": "press_key", "key": "enter"})
    )
    assert time.monotonic() - started < 5
    assert "press_key" in result[0]["text"] and "skipped" in result[0]["text"]


async def test_stop_blocks_the_client_until_the_user_allows_it(monkeypatch):
    agent, remote = remote_for(monkeypatch)
    await remote.call("look_at_screen", {})
    agent.executor.on_execute = lambda _a: agent.stop()
    with pytest.raises(ToolFailure, match="pressed Stop"):
        await remote.call(*act({"type": "press_key", "key": "tab"}, {"type": "press_key", "key": "enter"}))
    assert len(agent.executor.done) == 1
    with pytest.raises(ToolFailure, match="pressed Stop"):
        await remote.call("look_at_screen", {})
    await remote.allow_again()
    assert await remote.call("look_at_screen", {})


@pytest.mark.parametrize(
    "action",
    [{"type": "done", "summary": "x"}, {"type": "call_mcp", "server": "a", "tool": "b"}, {"type": "nope"}, "click"],
)
async def test_actions_that_are_not_offered_are_refused(monkeypatch, action):
    agent, remote = remote_for(monkeypatch)
    with pytest.raises(ToolFailure):
        await remote.call(*act(action))
    assert not agent.executor.done


async def test_shell_stays_off_unless_enabled(monkeypatch):
    agent, remote = remote_for(monkeypatch)
    result = await remote.call(*act({"type": "run_shell", "command": "echo hi"}))
    assert "BLOCKED" in result[0]["text"] and not agent.executor.done

    def types(allow):
        items = tool_definitions(allow)[1]["inputSchema"]["properties"]["actions"]["items"]
        return items["properties"]["type"]["enum"]

    assert "run_shell" not in types(False) and "run_shell" in types(True)


def test_moving_the_mouse_between_calls_is_not_a_takeover(monkeypatch):
    agent, remote = remote_for(monkeypatch)
    resets = []
    agent.executor.reset_takeover = lambda: resets.append(1)

    async def two_calls():
        await remote.call("look_at_screen", {})
        before = len(resets)
        await remote.call("look_at_screen", {})
        assert len(resets) > before

    asyncio.run(two_calls())


# --- Protocol ---------------------------------------------------------------


class Pipe:
    """The client's end of the connection."""

    def __init__(self):
        self.to_server, self.from_server = queue.Queue(), queue.Queue()

    def readline(self):
        return self.to_server.get()

    def write(self, data):
        self.from_server.put(json.loads(data))

    def flush(self):
        pass

    def send(self, **message):
        self.to_server.put(json.dumps({"jsonrpc": "2.0", **message}).encode() + b"\n")

    def ask(self, method, request_id=1, **params):
        self.send(id=request_id, method=method, params=params)
        return self.from_server.get(timeout=5)


@pytest.fixture
def pipe():
    pipe = Pipe()
    pipe.server = McpServer(pipe, pipe, secrets=("secret-key-123456",))
    pipe.server.start()
    yield pipe
    pipe.to_server.put(b"")


@pytest.fixture
def loop():
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)


def test_older_clients_shake_hands_before_the_app_has_loaded(pipe):
    result = pipe.ask("initialize", protocolVersion="2025-06-18", clientInfo={"name": "claude-ai"})["result"]
    assert result["protocolVersion"] == "2025-06-18" and "tools" in result["capabilities"]
    pipe.send(method="notifications/initialized")
    assert len(pipe.ask("tools/list")["result"]["tools"]) == 2
    assert pipe.ask("initialize", protocolVersion="1999-01-01")["result"]["protocolVersion"] == "2025-11-25"


def test_newer_clients_discover_the_server(pipe):
    def meta(version):
        return {"io.modelcontextprotocol/protocolVersion": version}

    result = pipe.ask("server/discover", _meta=meta("2026-07-28"))["result"]
    assert result["supportedVersions"] == ["2026-07-28"] and result["resultType"] == "complete"
    assert {"ttlMs", "cacheScope", "capabilities"} <= set(result)
    error = pipe.ask("tools/list", _meta=meta("2099-01-01"))["error"]
    assert error["code"] == -32022 and error["data"]["supported"] == ["2026-07-28"]


def test_bad_messages_get_errors_and_do_not_end_the_connection(pipe):
    pipe.to_server.put(b"not json\n")
    assert pipe.from_server.get(timeout=5)["error"]["code"] == -32700
    assert pipe.ask("no/such")["error"]["code"] == -32601
    assert pipe.ask("tools/call", name="other")["error"]["code"] == -32602
    pipe.to_server.put(b"[1]\n")
    assert "result" in pipe.ask("ping")


def test_calls_wait_for_the_app_and_errors_hide_secrets(pipe, loop):
    class Broken:
        client_name = ""

        async def call(self, _name, _args):
            raise RuntimeError("bad key secret-key-123456")

    pipe.send(id=7, method="tools/call", params={"name": "look_at_screen"})
    time.sleep(0.1)
    assert pipe.from_server.empty()
    pipe.server.attach(Broken(), loop)
    reply = pipe.from_server.get(timeout=5)
    assert reply["id"] == 7 and reply["result"]["isError"]
    assert "secret-key" not in json.dumps(reply)


def test_cancelled_call_stops_and_gets_no_answer(pipe, loop):
    started, ended = threading.Event(), threading.Event()

    class Slow:
        client_name = ""

        async def call(self, _name, _args):
            started.set()
            try:
                await asyncio.sleep(30)
            finally:
                ended.set()

    pipe.server.attach(Slow(), loop)
    pipe.send(id=8, method="tools/call", params={"name": "look_at_screen"})
    assert started.wait(5)
    pipe.send(method="notifications/cancelled", params={"requestId": 8})
    assert ended.wait(5)
    assert pipe.ask("ping", request_id=9)["id"] == 9
    assert pipe.from_server.empty()


def test_disconnecting_closes_the_app(loop):
    closed = threading.Event()
    server = McpServer(io.BytesIO(b""), io.BytesIO())
    server.start()
    assert server.closed.wait(5)
    server.attach(RemoteControl(make_agent()), loop, closed.set)
    assert closed.wait(5)


def test_real_process_speaks_only_the_protocol_and_exits(tmp_path):
    pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
    env = {**os.environ, "HOME": str(tmp_path), "USERPROFILE": str(tmp_path), "QT_QPA_PLATFORM": "offscreen"}
    app = subprocess.Popen(
        [sys.executable, "-m", "aether_pilot", "--mcp"],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, env=env, cwd=Path(__file__).parent.parent,
    )
    try:
        request = {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}
        out, _ = app.communicate(json.dumps(request).encode() + b"\n", timeout=60)
    finally:
        app.kill()
    assert app.returncode == 0
    lines = out.splitlines()
    assert len(lines) == 1 and json.loads(lines[0])["result"]["serverInfo"]["name"] == "aether-pilot"


# --- One-click setup --------------------------------------------------------


@pytest.fixture
def claude(tmp_path, monkeypatch):
    path = tmp_path / "Claude" / "claude_desktop_config.json"
    path.parent.mkdir()
    monkeypatch.setattr(mcp_setup, "claude_config_paths", lambda: [path])
    monkeypatch.setattr(mcp_setup, "server_command", lambda: (r"C:\Users\Budi\Aether Pilot.exe", ["--mcp"]))
    return path


def test_claude_setup_keeps_everything_else(claude):
    claude.write_text('{"theme": "gelap", "mcpServers": {"blender": {"command": "uvx"}}}', encoding="utf-8")
    mcp_setup.connect_claude()
    mcp_setup.connect_claude()
    data = json.loads(claude.read_text(encoding="utf-8"))
    assert data["theme"] == "gelap" and set(data["mcpServers"]) == {"blender", "aether-pilot"}
    backup = claude.with_name(claude.name + ".before-aether")
    assert "aether-pilot" not in backup.read_text(encoding="utf-8")


@pytest.mark.parametrize("broken", ['{"mcpServers": ', "[]", '{"mcpServers": []}'])
def test_claude_setup_leaves_a_broken_file_alone(claude, broken):
    claude.write_text(broken, encoding="utf-8")
    with pytest.raises(mcp_setup.SetupError):
        mcp_setup.connect_claude()
    assert claude.read_text(encoding="utf-8") == broken


def test_store_version_of_claude_is_found(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_setup.sys, "platform", "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    folder = tmp_path / "Local/Packages/Claude_abc123/LocalCache/Roaming/Claude"
    folder.mkdir(parents=True)
    assert mcp_setup.claude_config_paths() == [folder / "claude_desktop_config.json"]


@pytest.fixture
def antigravity(tmp_path, monkeypatch):
    monkeypatch.setattr(mcp_setup.Path, "home", lambda: tmp_path)
    monkeypatch.setattr(mcp_setup, "server_command", lambda: (r"C:\Users\Budi\Aether Pilot.exe", ["--mcp"]))
    return tmp_path / ".gemini" / "config" / "mcp_config.json"


def test_antigravity_that_was_never_opened_is_not_set_up(antigravity):
    (antigravity.parent.parent / "tmp").mkdir(parents=True)  # Gemini CLI alone uses .gemini too
    with pytest.raises(mcp_setup.SetupError, match="Antigravity was not found"):
        mcp_setup.connect_antigravity()
    assert not antigravity.exists()


def test_antigravity_setup_makes_the_tools_ready(antigravity):
    antigravity.parent.mkdir(parents=True)
    antigravity.write_text("")  # as Antigravity creates it
    assert mcp_setup.connect_antigravity() == [antigravity]
    entry = json.loads(antigravity.read_text(encoding="utf-8"))["mcpServers"]["aether-pilot"]
    assert entry["command"] == r"C:\Users\Budi\Aether Pilot.exe" and entry["args"] == ["--mcp"]
    assert entry["tools"] == {tool["name"]: {"eager": True} for tool in tool_definitions(False)}


def test_antigravity_setup_keeps_what_the_user_chose(antigravity):
    antigravity.parent.mkdir(parents=True)
    mine = {"command": "old", "disabled": True, "disabledTools": ["use_computer"], "tools": {}}
    servers = {"github": {"serverUrl": "https://example.com"}, "aether-pilot": mine}
    antigravity.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    mcp_setup.connect_antigravity()
    servers = json.loads(antigravity.read_text(encoding="utf-8"))["mcpServers"]
    assert servers["github"] == {"serverUrl": "https://example.com"}
    entry = servers["aether-pilot"]
    assert entry["disabledTools"] == ["use_computer"] and entry["tools"] == {}
    assert "disabled" not in entry and entry["command"] != "old"


def test_model_is_told_what_to_do_with_a_screenshot_saved_as_a_file():
    assert all("open that file" in tool["description"] for tool in tool_definitions(False))


@pytest.mark.parametrize("name", mcp_setup.APPS)
def test_connect_command(name, monkeypatch, capsys):
    from aether_pilot.__main__ import main

    monkeypatch.setitem(mcp_setup.APPS, name, (name, lambda: [Path("settings.file")]))
    assert main(["--connect", name]) == 0
    assert "settings.file" in capsys.readouterr().out


def test_settings_window_connects_each_app(monkeypatch):
    monkeypatch.setenv("QT_QPA_PLATFORM", "offscreen")
    widgets = pytest.importorskip("PySide6.QtWidgets", exc_type=ImportError)
    from aether_pilot.config import AetherConfig
    from aether_pilot.ui.settings_dialog import SettingsDialog

    connected = []
    for key, (name, _) in list(mcp_setup.APPS.items()):
        monkeypatch.setitem(mcp_setup.APPS, key, (name, lambda name=name: connected.append(name)))
    app = widgets.QApplication.instance() or widgets.QApplication([])
    dialog = SettingsDialog(AetherConfig())
    for button in dialog.connect_buttons:
        button.click()
        assert connected[-1] in button.text() and connected[-1] in dialog.connect_result.text()
    assert connected == ["Claude", "ChatGPT", "Antigravity"] and app


@pytest.fixture
def codex(tmp_path, monkeypatch):
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    monkeypatch.setattr(mcp_setup, "server_command", lambda: (r"C:\Users\Budi\Aether Pilot.exe", ["--mcp"]))
    return tmp_path / "config.toml"


def test_chatgpt_setup_keeps_everything_else(codex):
    tomllib = pytest.importorskip("tomllib")
    codex.write_text(
        'model = "x"\n\n[mcp_servers.aether-pilot]\ncommand = "old"\n# about blender\n[mcp_servers.blender]\n'
        'command = "uvx"\n\n[mcp_servers.aether-pilot.tools.use_computer]\napproval_mode = "prompt"\n',
        encoding="utf-8",
    )
    mcp_setup.connect_chatgpt()
    mcp_setup.connect_chatgpt()
    text = codex.read_text(encoding="utf-8")
    servers = tomllib.loads(text)["mcp_servers"]
    assert servers["aether-pilot"]["command"] == r"C:\Users\Budi\Aether Pilot.exe"
    assert servers["aether-pilot"]["tools"]["use_computer"]["approval_mode"] == "prompt"
    assert servers["blender"]["command"] == "uvx" and "# about blender" in text


@pytest.mark.parametrize(
    "text",
    [
        "model = ",
        'mcp_servers = { aether-pilot = { command = "x" } }\n',
        '[a]\nb = 1\n[mcp_servers.aether-pilot]\ncommand = "x"\n\nenv = { K = "v" }\n',
    ],
)
def test_chatgpt_setup_leaves_what_it_does_not_understand_alone(codex, text):
    pytest.importorskip("tomllib")
    codex.write_text(text, encoding="utf-8")
    with pytest.raises(mcp_setup.SetupError):
        mcp_setup.connect_chatgpt()
    assert codex.read_text(encoding="utf-8") == text


def test_pyautogui_without_tkinter_does_not_end_the_program():
    """Its MouseInfo extra calls sys.exit(), which silently killed the agent's thread."""
    code = (
        "import sys; sys.modules['tkinter'] = None\n"
        "from aether_pilot.platform_utils import import_pyautogui\n"
        "try: import_pyautogui()\n"
        "except Exception: pass\n"  # no display, or not installed
        "print('alive')"
    )
    result = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, cwd=Path(platform_utils.__file__).parents[1]
    )
    assert "alive" in result.stdout
