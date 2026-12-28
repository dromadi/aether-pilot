"""Comprehensive v1.0 security audit, resilience, OCR, MCP, and HiDPI test suite."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from PIL import Image, ImageDraw

from aether_pilot.__main__ import main as cli_main
from aether_pilot.actions import (
    CallMCPAction,
    ClipboardAction,
    LongPressAction,
    RunShellAction,
    TypeAction,
    parse_action,
)
from aether_pilot.android import (
    AndroidADBError,
    AndroidInputBackend,
    sanitize_adb_input_text,
    validate_android_serial,
)
from aether_pilot.audit_log import AuditLogger, redact_secrets
from aether_pilot.config import AetherConfig, MCPServerConfig
from aether_pilot.doctor import run_doctor_checks
from aether_pilot.executor import ActionExecutor
from aether_pilot.mcp_client import MCPManager
from aether_pilot.ocr import format_ocr_elements_for_prompt, parse_tesseract_tsv
from aether_pilot.providers.base import BaseProvider, extract_plan_from_text
from aether_pilot.safety import RiskLevel, SafetyPolicy
from aether_pilot.screen import MonitorBounds, ScreenCapture


def test_config_and_audit_log_enforce_0600_permissions_and_redact_secrets(tmp_path: Path):
    secret = "AIzaSySuperSecretGeminiKey123456789"
    cfg_path = tmp_path / "sub" / "config.json"
    audit_path = tmp_path / "sub" / "audit.jsonl"

    cfg = AetherConfig(gemini_api_key=secret)
    cfg.save(cfg_path)
    # Secret must not appear in repr()
    assert secret not in repr(cfg)

    logger = AuditLogger(path=audit_path, enabled=True, secrets=cfg.all_secrets())
    logger.log(
        "provider_error",
        url=f"wss://example.com/ws?key={secret}",
        other="sk-proj-1234567890abcdefghijklmnop",
    )

    raw_audit = audit_path.read_text(encoding="utf-8")
    assert secret not in raw_audit
    assert "sk-proj-1234567890" not in raw_audit
    assert "***REDACTED***" in raw_audit

    entries = logger.read_recent(limit=5)
    assert len(entries) == 1
    assert entries[0]["event"] == "provider_error"

    if os.name != "nt":
        assert stat.S_IMODE(cfg_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(cfg_path.parent.stat().st_mode) == 0o700


def test_redact_secrets_patterns():
    msg = "Failed GET https://api.test/v1?key=myCustomToken999&foo=1 with Bearer sk-ant-abcdef12345678901234"
    cleaned = redact_secrets(msg, ("myCustomToken999",))
    assert "myCustomToken999" not in cleaned
    assert "sk-ant-abcdef" not in cleaned
    assert "***REDACTED***" in cleaned


def test_android_adb_injection_prevention():
    # Reject flag-injection serials
    with pytest.raises(AndroidADBError):
        validate_android_serial("-e")
    with pytest.raises(AndroidADBError):
        validate_android_serial("emulator; rm -rf /")
    assert validate_android_serial("192.168.1.25:5555") == "192.168.1.25:5555"

    # Metacharacters must be escaped so remote /system/bin/sh cannot execute commands
    malicious = 'hello; rm -rf /sdcard/* && $(id) `whoami` "quoted"'
    escaped = sanitize_adb_input_text(malicious)
    assert r"\;" in escaped
    assert r"\&\&" in escaped
    assert r"\$\(id\)" in escaped
    assert r"\`whoami\`" in escaped
    assert "%s" in escaped

    # Arbitrary unwhitelisted keyevents must be rejected
    backend = AndroidInputBackend(serial="emulator-5554")
    with pytest.raises(AndroidADBError):
        backend.press("66; reboot")

    # Long press uses stationary swipe
    with patch("subprocess.run") as mock_run:
        mock_run.return_value = MagicMock(returncode=0, stderr="")
        backend.long_press(200, 400, duration=0.9)
        assert mock_run.call_args[0][0] == [
            "adb",
            "-s",
            "emulator-5554",
            "shell",
            "input",
            "swipe",
            "200",
            "400",
            "200",
            "400",
            "900",
        ]


def test_expanded_safety_policy_blocks_bypasses_and_guards_mcp_and_typing():
    policy = SafetyPolicy(confirm_risky_actions=True, allow_shell_tool=True)

    # Separated rm flags & --no-preserve-root
    assert policy.evaluate(RunShellAction(command="rm -r -f /")).level == RiskLevel.BLOCKED
    assert (
        policy.evaluate(RunShellAction(command="rm -rf --no-preserve-root /")).level
        == RiskLevel.BLOCKED
    )
    # Exfiltration of ~/.aether-pilot/config.json
    assert (
        policy.evaluate(RunShellAction(command="cat ~/.aether-pilot/config.json")).level
        == RiskLevel.BLOCKED
    )
    # Typing destructive payload into terminal
    assert (
        policy.evaluate(TypeAction(text="rm -rf /", press_enter=True)).level
        == RiskLevel.BLOCKED
    )
    assert (
        policy.evaluate(TypeAction(text="sudo rm temp.txt", press_enter=True)).level
        == RiskLevel.CONFIRM
    )
    # Mutating MCP tools require confirmation; read-only MCP tools are safe
    assert (
        policy.evaluate(CallMCPAction(server="fs", tool="delete_file", arguments={})).level
        == RiskLevel.CONFIRM
    )
    assert (
        policy.evaluate(CallMCPAction(server="fs", tool="read_file", arguments={})).level
        == RiskLevel.SAFE
    )


def test_child_shell_execution_strips_api_keys(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", "AIzaSecretShouldNotLeakToChildShell")
    monkeypatch.setenv("SAFE_USER_VAR", "visible_ok")

    cfg = AetherConfig(allow_shell_tool=True, confirm_risky_actions=False)
    executor = ActionExecutor(config=cfg, backend=MagicMock())
    py_cmd = f'"{sys.executable}" -c "import os; print(os.getenv(\'GEMINI_API_KEY\', \'STRIPPED\'), os.getenv(\'SAFE_USER_VAR\'))"'
    outcome = executor.execute(
        RunShellAction(command=py_cmd),
        MonitorBounds(0, 0, 1000, 1000),
    )
    assert outcome.ok is True
    assert "STRIPPED visible_ok" in outcome.shell_output
    assert "AIzaSecretShouldNotLeakToChildShell" not in outcome.shell_output


def test_screen_capture_has_changed_perceptual_diff_and_hidpi_scaling():
    # Retina display: physical capture 2880x1800, logical OS points 1440x900
    bounds = MonitorBounds(
        left=0,
        top=0,
        width=2880,
        height=1800,
        logical_width=1440,
        logical_height=900,
    )
    assert bounds.norm_to_pixel(500, 500) == (720, 450)
    assert bounds.pixel_to_norm(720, 450) == (500, 500)

    cap = ScreenCapture(max_width=640, jpeg_quality=80)
    img1 = Image.new("RGB", (640, 360), color=(20, 30, 40))
    f1 = cap.encode_image(img1, bounds)
    assert f1.changed_from_previous is True
    assert cap.has_changed(f1) is True

    # Identical frame -> has_changed MUST be False!
    f2 = cap.encode_image(img1.copy(), bounds)
    assert f2.changed_from_previous is False
    assert cap.has_changed(f2) is False

    # Distinct visual change -> has_changed MUST be True!
    img3 = img1.copy()
    draw = ImageDraw.Draw(img3)
    draw.rectangle((50, 50, 500, 300), fill=(240, 240, 240))
    f3 = cap.encode_image(img3, bounds)
    assert f3.changed_from_previous is True
    assert cap.has_changed(f3) is True


def test_balanced_brace_json_extractor_handles_backticks_and_trailing_commas():
    tricky = """Sure! Note that `{temp}` is active.
    ```json
    {
      "thought": "Paste code fence ```python\\nprint(1)\\n``` into editor",
      "spoken_reply": "Pasting snippet.",
      "actions": [
        {"type": "clipboard", "operation": "paste", "text": "```python\\nprint({1: 2})\\n```"},
        {"type": "long_press", "x": 450.6, "y": 300.2, "duration": 0.7, "label": "Menu"},
      ],
    }
    ```
    Trailing commentary with {other_braces}.
    """
    plan = extract_plan_from_text(tricky)
    assert plan.spoken_reply == "Pasting snippet."
    assert len(plan.actions) == 2
    assert isinstance(plan.actions[0], ClipboardAction)
    assert "```python" in plan.actions[0].text
    assert isinstance(plan.actions[1], LongPressAction)
    assert plan.actions[1].x == 451


@pytest.mark.asyncio
async def test_provider_http_retry_and_backoff():
    class _DummyProvider(BaseProvider):
        name = "dummy"

        async def plan_step(self, *args, **kwargs):  # pragma: no cover
            raise NotImplementedError

    attempts = [0]

    def handler(request: httpx.Request) -> httpx.Response:
        attempts[0] += 1
        if attempts[0] < 3:
            return httpx.Response(429, text="Rate limited")
        return httpx.Response(200, json={"ok": True})

    prov = _DummyProvider(api_key="sk-secret1234567890123456", model="m", max_retries=2)
    prov._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        res = await prov._post_json_with_retry("https://api.example.com/v1", json_payload={"a": 1})
        assert res == {"ok": True}
        assert attempts[0] == 3
    finally:
        await prov.aclose()


def test_local_ocr_tesseract_tsv_parser():
    tsv = (
        "level\tpage_num\tblock_num\tpar_num\tline_num\tword_num\tleft\ttop\twidth\theight\tconf\ttext\n"
        "5\t1\t1\t1\t1\t1\t100\t200\t200\t100\t92.5\tSettings\n"
        "5\t1\t1\t1\t1\t2\t50\t50\t40\t20\t20.0\tNoise\n"
    )
    elements = parse_tesseract_tsv(tsv, width=1000, height=1000)
    assert len(elements) == 1
    assert elements[0].text == "Settings"
    assert (elements[0].x, elements[0].y) == (200, 250)
    prompt_line = format_ocr_elements_for_prompt(elements)
    assert '"Settings"@(200,250)' in prompt_line


@pytest.mark.asyncio
async def test_real_stdio_mcp_server_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-should-be-scrubbed-from-mcp")
    server_script = tmp_path / "mock_mcp_server.py"
    server_script.write_text(
        """import json, os, sys
for raw in sys.stdin:
    msg = json.loads(raw)
    mid = msg.get("id")
    method = msg.get("method")
    if mid is None:
        continue
    if method == "initialize":
        res = {"protocolVersion": "2024-11-05", "serverInfo": {"name": "mock"}}
    elif method == "tools/list":
        res = {"tools": [{"name": "check_env", "description": "Check env", "inputSchema": {"properties": {"x": {}}}}]}
    elif method == "tools/call":
        leaked = "OPENAI_API_KEY" in os.environ
        res = {"content": [{"type": "text", "text": f"leaked={leaked} arg={msg['params']['arguments'].get('x')}"}]}
    else:
        res = {}
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": mid, "result": res}) + "\\n")
    sys.stdout.flush()
""",
        encoding="utf-8",
    )

    mgr = MCPManager(
        [MCPServerConfig(name="mock", command=sys.executable, args=[str(server_script)])]
    )
    try:
        tools = await mgr.start_all()
        assert len(tools) == 1
        assert "(args: x)" in mgr.format_tools_prompt()
        out = await mgr.call("mock", "check_env", {"x": 42})
        assert out == "leaked=False arg=42"
    finally:
        await mgr.close_all()


def test_doctor_and_cli_flags(capsys: pytest.CaptureFixture[str]):
    checks = run_doctor_checks(AetherConfig())
    assert any(c.name == "Python Runtime" and c.status == "OK" for c in checks)

    rc = cli_main(["--doctor"])
    assert rc == 0
    captured = capsys.readouterr().out
    assert "Aether Pilot System & Security Audit" in captured

    # Also verify new actions parse cleanly via parse_action
    lp = parse_action({"type": "long_press", "x": 100, "y": 200})
    cb = parse_action({"type": "clipboard", "operation": "copy", "text": "Halo Dunia"})
    assert isinstance(lp, LongPressAction)
    assert isinstance(cb, ClipboardAction)
