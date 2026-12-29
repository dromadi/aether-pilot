"""Tests for Aether Pilot v2.1.0: onboarding, provider probe, icons, packaging & platform helpers."""

from __future__ import annotations

import os
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from PIL import Image

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_SCRIPTS_DIR = REPO_ROOT / "packaging"
if str(PKG_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(PKG_SCRIPTS_DIR))

from build_binary import build_pyinstaller_args, patch_macos_info_plist  # noqa: E402
from generate_icons import generate_icons  # noqa: E402

from aether_pilot.config import AetherConfig, ProviderName  # noqa: E402
from aether_pilot.onboarding_probe import verify_provider_connection_async  # noqa: E402
from aether_pilot.platform_utils import is_frozen_app, windows_no_window_kwargs  # noqa: E402


def test_config_needs_onboarding_states(monkeypatch: pytest.MonkeyPatch):
    assert AetherConfig(provider=ProviderName.GEMINI, gemini_api_key="").needs_onboarding() is True
    assert (
        AetherConfig(provider=ProviderName.GEMINI, gemini_api_key="AIzaTestKey123456").needs_onboarding()
        is False
    )
    assert AetherConfig(provider=ProviderName.OLLAMA).needs_onboarding() is False
    assert (
        AetherConfig(
            provider=ProviderName.OPENAI,
            openai_api_key="",
            onboarding_completed=True,
        ).needs_onboarding()
        is False
    )


def test_config_loads_user_home_dotenv(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    user_dir = tmp_path / ".aether-pilot"
    user_dir.mkdir(parents=True)
    (user_dir / ".env").write_text("OPENROUTER_API_KEY=sk-or-from-home-dotenv-999\n", encoding="utf-8")

    cfg = AetherConfig.load(path=user_dir / "config.json", load_env=True)
    assert cfg.openrouter_api_key == "sk-or-from-home-dotenv-999"


@pytest.mark.asyncio
async def test_verify_provider_connection_ollama_states():
    def ready_handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/tags"
        return httpx.Response(200, json={"models": [{"name": "qwen2.5vl:7b"}]})

    cfg = AetherConfig(
        provider=ProviderName.OLLAMA,
        model="qwen2.5vl:7b",
        ollama_base_url="http://localhost:11434",
    )
    ok, msg = await verify_provider_connection_async(
        cfg, transport=httpx.MockTransport(ready_handler)
    )
    assert ok is True
    assert "ready" in msg.lower()

    def missing_model_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"models": [{"name": "llama3.2:3b"}]})

    ok2, msg2 = await verify_provider_connection_async(
        cfg, transport=httpx.MockTransport(missing_model_handler)
    )
    assert ok2 is True
    assert "ollama pull qwen2.5vl:7b" in msg2


@pytest.mark.asyncio
async def test_verify_provider_connection_cloud_and_redaction():
    secret = "AIzaSyVerySecretOnboardingKey123456"

    # Missing key fails early without network request
    no_key_ok, no_key_msg = await verify_provider_connection_async(
        AetherConfig(provider=ProviderName.GEMINI, gemini_api_key="")
    )
    assert no_key_ok is False
    assert "api key" in no_key_msg.lower()

    # Valid Gemini key returns True
    def gemini_ok(request: httpx.Request) -> httpx.Response:
        assert request.headers["x-goog-api-key"] == secret and secret not in str(request.url)
        return httpx.Response(200, json={"models": []})

    ok, msg = await verify_provider_connection_async(
        AetherConfig(provider=ProviderName.GEMINI, gemini_api_key=secret),
        transport=httpx.MockTransport(gemini_ok),
    )
    assert ok is True
    assert "verified" in msg.lower()

    # OpenAI 401 redacts API key
    oa_secret = "sk-proj-onboardingsecret9876543210"

    def openai_401(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text=f"Invalid key {oa_secret}")

    bad_ok, bad_msg = await verify_provider_connection_async(
        AetherConfig(provider=ProviderName.OPENAI, openai_api_key=oa_secret),
        transport=httpx.MockTransport(openai_401),
    )
    assert bad_ok is False
    assert oa_secret not in bad_msg
    assert "***REDACTED***" in bad_msg


def test_generate_icons_creates_png_and_ico(tmp_path: Path):
    out = generate_icons(output_dir=tmp_path)
    assert out["png"].exists()
    assert out["ico"].exists()

    with Image.open(out["png"]) as png_img:
        assert png_img.size == (256, 256)
        assert png_img.mode == "RGBA"

    assert out["ico"].stat().st_size > 100


def test_build_pyinstaller_args_and_macos_plist(tmp_path: Path):
    entry = tmp_path / "pyinstaller_entry.py"
    assets = tmp_path / "assets"
    assets.mkdir()
    (assets / "icon.ico").write_bytes(b"ico")
    (assets / "icon.icns").write_bytes(b"icns")

    win_args = build_pyinstaller_args("win32", entry, assets)
    assert "--onefile" in win_args
    assert "--windowed" in win_args
    assert "AetherPilot-Windows-x64" in win_args
    assert str(assets / "icon.ico") in win_args
    assert "pynput" in win_args

    mac_args = build_pyinstaller_args("darwin", entry, assets)
    assert "--onedir" in mac_args
    assert "--windowed" in mac_args
    assert "com.dromadi.aetherpilot" in mac_args
    assert str(assets / "icon.icns") in mac_args

    linux_onefile = build_pyinstaller_args("linux", entry, assets, onefile_linux=True)
    assert "--onefile" in linux_onefile
    assert "AetherPilot-Linux-x86_64" in linux_onefile

    # Without these the Linux app cannot see Esc being pressed twice
    assert {"pynput.keyboard._xorg", "pynput.mouse._xorg"} <= set(linux_onefile)
    assert "pynput.keyboard._xorg" not in win_args + mac_args

    linux_onedir = build_pyinstaller_args("linux", entry, assets, onefile_linux=False)
    assert "--onedir" in linux_onedir
    assert "AetherPilot" in linux_onedir

    plist_path = tmp_path / "Info.plist"
    with plist_path.open("wb") as fh:
        plistlib.dump({"CFBundleName": "AetherPilot"}, fh)

    patch_macos_info_plist(plist_path, version="2.1.0")
    with plist_path.open("rb") as fh:
        updated = plistlib.load(fh)

    assert updated["CFBundleShortVersionString"] == "2.1.0"
    assert updated["CFBundleVersion"] == "2.1.0"
    assert updated["NSHighResolutionCapable"] is True
    assert "NSAccessibilityUsageDescription" in updated
    assert "NSScreenCaptureUsageDescription" in updated
    assert "NSMicrophoneUsageDescription" in updated


def test_platform_utils_frozen_and_windows_kwargs():
    assert is_frozen_app() is False

    with patch.object(os, "name", "nt"):
        kwargs = windows_no_window_kwargs()
        assert "creationflags" in kwargs
        assert kwargs["creationflags"] > 0

    with patch.object(os, "name", "posix"):
        assert windows_no_window_kwargs() == {}


def test_pypi_packaging_not_shadowed_from_repo_root():
    """Ensure ./packaging directory never shadows PyPI's `packaging` module (used by PyInstaller)."""
    assert not (PKG_SCRIPTS_DIR / "__init__.py").exists()
    proc = subprocess.run(
        [sys.executable, "-c", "import packaging.requirements, packaging.version"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"PyPI packaging shadowed in repo root: {proc.stderr}"


def _find_working_bash() -> str | None:
    """Return a functional bash executable, skipping Windows System32 WSL stubs."""
    candidates: list[str] = []
    if os.name == "nt":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)", "LocalAppData"):
            base = os.environ.get(env_key)
            if base:
                candidates.append(str(Path(base) / "Git" / "bin" / "bash.exe"))
                candidates.append(str(Path(base) / "Git" / "usr" / "bin" / "bash.exe"))
        which_bash = shutil.which("bash")
        if which_bash and "system32" not in which_bash.lower():
            candidates.append(which_bash)
    else:
        which_bash = shutil.which("bash")
        if which_bash:
            candidates.append(which_bash)

    for candidate in candidates:
        if not Path(candidate).exists():
            continue
        try:
            probe = subprocess.run(
                [candidate, "--version"],
                capture_output=True,
                timeout=5,
                check=False,
            )
            if probe.returncode == 0:
                return candidate
        except OSError:
            continue
    return None


def test_shell_scripts_syntax_valid():
    bash_bin = _find_working_bash()
    for rel in (
        "install.sh",
        "AetherPilot-macOS.command",
        "packaging/build_appimage.sh",
    ):
        script_path = REPO_ROOT / rel
        assert script_path.exists(), f"Missing {rel}"
        raw_bytes = script_path.read_bytes()
        assert raw_bytes.startswith(b"#!/usr/bin/env bash"), f"Invalid shebang in {rel}"
        if bash_bin is not None:
            normalized = raw_bytes.replace(b"\r\n", b"\n")
            proc = subprocess.run(
                [bash_bin, "-n"],
                input=normalized,
                capture_output=True,
                check=False,
            )
            stderr = proc.stderr.decode("utf-8", errors="replace")
            assert proc.returncode == 0, f"bash -n failed for {rel}: {stderr}"
