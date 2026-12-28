"""Unit tests for Aether Pilot core modules: config, actions, screen, and safety."""

from __future__ import annotations

from pathlib import Path

import pytest
from PIL import Image

from aether_pilot.actions import (
    ActionType,
    AnnotateAction,
    ClickAction,
    HotkeyAction,
    RunShellAction,
    parse_action,
)
from aether_pilot.config import ActionSpeed, AetherConfig, ProviderName
from aether_pilot.safety import (
    DoubleEscDetector,
    MouseTakeoverDetector,
    RiskLevel,
    SafetyPolicy,
)
from aether_pilot.screen import MonitorBounds, ScreenCapture


def test_coordinate_clamping_and_parsing():
    act = parse_action({"type": "click", "x": 1500, "y": -50, "label": "Submit"})
    assert isinstance(act, ClickAction)
    assert act.x == 1000
    assert act.y == 0
    assert act.label == "Submit"

    ann = parse_action(
        {"type": "annotate", "kind": "box", "x": 500, "y": 500, "width": 200, "height": 100, "text": "Here"}
    )
    assert isinstance(ann, AnnotateAction)
    assert ann.type == ActionType.ANNOTATE

    with pytest.raises(ValueError):
        parse_action({"type": "teleport"})


def test_monitor_bounds_roundtrip():
    bounds = MonitorBounds(left=100, top=50, width=2000, height=1000)
    px, py = bounds.norm_to_pixel(500, 250)
    assert (px, py) == (1100, 300)
    nx, ny = bounds.pixel_to_norm(px, py)
    assert (nx, ny) == (500, 250)


def test_screen_capture_encoding():
    img = Image.new("RGB", (2560, 1440), color=(20, 40, 80))
    bounds = MonitorBounds(left=0, top=0, width=2560, height=1440)
    cap = ScreenCapture(max_width=1280, jpeg_quality=75)
    frame = cap.encode_image(img, bounds)
    assert frame.width == 1280
    assert frame.height == 720
    assert frame.data_url.startswith("data:image/jpeg;base64,")
    assert len(frame.sha256) == 64


def test_config_save_and_load(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    cfg_file = tmp_path / "config.json"
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("AETHER_PROVIDER", raising=False)
    monkeypatch.delenv("AETHER_MODEL", raising=False)

    cfg = AetherConfig(
        provider=ProviderName.OPENROUTER,
        model="qwen/qwen2.5-vl-72b-instruct",
        openrouter_api_key="or-test-key",
        action_speed=ActionSpeed.FAST,
    )
    cfg.save(cfg_file)

    loaded = AetherConfig.load(path=cfg_file, load_env=False)
    assert loaded.provider == ProviderName.OPENROUTER
    assert loaded.model == "qwen/qwen2.5-vl-72b-instruct"
    assert loaded.active_api_key() == "or-test-key"
    assert loaded.speed_profile()["move_duration"] == 0.08


def test_safety_policy_classification():
    policy = SafetyPolicy(confirm_risky_actions=True, allow_shell_tool=True)

    # Normal UI click is safe
    assert policy.evaluate(ClickAction(x=100, y=100, label="Search box")).level == RiskLevel.SAFE

    # Destructive / financial UI click requires confirmation (English & Indonesian)
    assert policy.evaluate(ClickAction(x=100, y=100, label="Delete account")).level == RiskLevel.CONFIRM
    assert policy.evaluate(ClickAction(x=100, y=100, label="Kirim pesan")).level == RiskLevel.CONFIRM
    assert policy.evaluate(ClickAction(x=100, y=100, label="Bayar sekarang")).level == RiskLevel.CONFIRM

    # Risky hotkey requires confirmation
    assert policy.evaluate(HotkeyAction(keys=["Alt", "F4"])).level == RiskLevel.CONFIRM
    assert policy.evaluate(HotkeyAction(keys=["ctrl", "c"])).level == RiskLevel.SAFE

    # Catastrophic shell command is strictly blocked
    assert policy.evaluate(RunShellAction(command="rm -rf /")).level == RiskLevel.BLOCKED

    # Shell disabled policy blocks all shell commands
    no_shell = SafetyPolicy(confirm_risky_actions=True, allow_shell_tool=False)
    assert no_shell.evaluate(RunShellAction(command="ls -la")).level == RiskLevel.BLOCKED


def test_double_esc_detector():
    now = [0.0]
    detector = DoubleEscDetector(window_seconds=1.0, clock=lambda: now[0])

    assert detector.register_esc() is False
    now[0] = 0.5
    assert detector.register_esc() is True

    # After firing, resets cleanly; slow presses do not trigger
    now[0] = 2.0
    assert detector.register_esc() is False
    now[0] = 3.5
    assert detector.register_esc() is False


def test_mouse_takeover_detector():
    det = MouseTakeoverDetector(threshold_px=40)
    assert det.check_takeover(500, 500) is False

    det.record_agent_position(500, 500)
    assert det.check_takeover(510, 510) is False  # within threshold (~14px)
    assert det.check_takeover(600, 500) is True   # 100px away -> takeover!
