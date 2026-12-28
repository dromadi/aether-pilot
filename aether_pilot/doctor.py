"""System & security self-audit (`aether-pilot --doctor`) for Aether Pilot v2.0."""

from __future__ import annotations

import os
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path

from aether_pilot.accessibility import detect_desktop_accessibility_backend
from aether_pilot.audit_log import default_audit_log_path
from aether_pilot.browser_bridge import find_chromium_binary
from aether_pilot.config import AetherConfig, ProviderName, default_config_path
from aether_pilot.ocr import is_ocr_available
from aether_pilot.tts import is_system_tts_available
from aether_pilot.voice import is_echo_cancellation_available, is_microphone_available


@dataclass(frozen=True)
class CheckResult:
    name: str
    status: str  # "OK" | "WARN" | "INFO"
    detail: str


def _check_file_permissions(path: Path) -> CheckResult:
    if not path.exists():
        return CheckResult(path.name, "INFO", f"Not created yet ({path})")
    if os.name == "nt":
        return CheckResult(path.name, "OK", f"Present ({path})")
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        return CheckResult(
            path.name,
            "WARN",
            f"Permissions are {oct(mode)} (recommended 0o600); run `config.save()` to tighten.",
        )
    return CheckResult(path.name, "OK", f"Strict owner-only permissions ({oct(mode)})")


def run_doctor_checks(config: AetherConfig) -> list[CheckResult]:
    """Audit environment dependencies, security file permissions, and v2.0 precision engines."""
    checks: list[CheckResult] = []

    # 1. Python runtime
    py_ver = f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}"
    checks.append(CheckResult("Python Runtime", "OK", f"Python {py_ver} on {sys.platform}"))

    # 2. Security file permissions
    checks.append(_check_file_permissions(default_config_path()))
    checks.append(_check_file_permissions(default_audit_log_path()))

    # 3. Active AI provider readiness
    if config.provider == ProviderName.OLLAMA:
        checks.append(
            CheckResult(
                "AI Provider",
                "OK",
                f"Ollama Local ({config.model} @ {config.ollama_base_url})",
            )
        )
    elif config.active_api_key():
        checks.append(
            CheckResult(
                "AI Provider",
                "OK",
                f"{config.provider.value} ({config.model}) — API key configured",
            )
        )
    else:
        checks.append(
            CheckResult(
                "AI Provider",
                "WARN",
                f"{config.provider.value} ({config.model}) — API key missing",
            )
        )

    # 4. Native UI Accessibility Tree & Browser CDP Bridge (v2.0 Precision Layer)
    ax_backend = detect_desktop_accessibility_backend()
    checks.append(
        CheckResult(
            "Native Accessibility",
            "OK" if ax_backend != "unavailable" else "INFO",
            f"Backend: {ax_backend} (enabled={config.enable_accessibility_tree})",
        )
    )

    browser_bin = find_chromium_binary()
    checks.append(
        CheckResult(
            "Browser CDP Bridge",
            "OK" if browser_bin else "INFO",
            (
                f"{browser_bin} (CDP {config.cdp_host}:{config.cdp_port})"
                if browser_bin
                else f"No local Chrome/Edge/Brave binary detected (CDP {config.cdp_host}:{config.cdp_port})"
            ),
        )
    )

    # 5. Screen capture & PySide6 availability
    for pkg in ("mss", "PIL", "PySide6", "pynput"):
        try:
            __import__(pkg)
            checks.append(CheckResult(f"Package: {pkg}", "OK", "Installed"))
        except Exception as exc:
            checks.append(CheckResult(f"Package: {pkg}", "WARN", f"Unavailable ({exc})"))

    # 6. Voice STT & Jarvis TTS
    mic_ok, mic_detail = is_microphone_available()
    checks.append(CheckResult("Microphone", "OK" if mic_ok else "INFO", mic_detail))
    echo_ok, echo_detail = is_echo_cancellation_available()
    checks.append(CheckResult("Echo Cancellation", "OK" if echo_ok else "INFO", echo_detail))
    try:
        import faster_whisper  # noqa: F401

        checks.append(
            CheckResult("Local Whisper STT", "OK", "faster-whisper installed (offline STT ready)")
        )
    except ImportError:
        checks.append(
            CheckResult(
                "Local Whisper STT",
                "INFO",
                "Optional (`pip install 'aether-pilot[local-voice]'` for offline STT)",
            )
        )

    tts_ok = is_system_tts_available()
    checks.append(
        CheckResult(
            "Jarvis System TTS",
            "OK" if tts_ok else "INFO",
            "Native OS speech binary available" if tts_ok else "No native OS TTS binary detected",
        )
    )

    # 7. Local OCR grounding
    ocr_ok = is_ocr_available()
    checks.append(
        CheckResult(
            "Local Screen OCR",
            "OK" if ocr_ok else "INFO",
            "Available (RapidOCR / Tesseract)"
            if ocr_ok
            else "Optional (install `tesseract-ocr` for OCR grounding)",
        )
    )

    # 8. Android ADB
    adb_bin = shutil.which("adb")
    checks.append(
        CheckResult(
            "Android ADB",
            "OK" if adb_bin else "INFO",
            f"Found at {adb_bin} (uiautomator XML supported)"
            if adb_bin
            else "Optional (install Android Platform Tools for --android)",
        )
    )

    # 9. Safety posture summary
    safety_flags = (
        f"confirm_risky={config.confirm_risky_actions}, "
        f"click_approval={config.click_approval_mode}, "
        f"ax_tree={config.enable_accessibility_tree}, "
        f"browser_cdp={config.enable_browser_bridge}, "
        f"shell_tool={config.allow_shell_tool}, "
        f"audit_log={config.enable_audit_log}"
    )
    checks.append(CheckResult("Safety Posture", "OK", safety_flags))

    return checks


def format_doctor_report(checks: list[CheckResult]) -> str:
    from aether_pilot import __app_name__, __version__

    icons = {"OK": "[OK]  ", "WARN": "[WARN]", "INFO": "[INFO]"}
    lines = [f"=== {__app_name__} v{__version__} System & Security Audit ==="]
    for item in checks:
        tag = icons.get(item.status, "[INFO]")
        lines.append(f"{tag} {item.name:<22} {item.detail}")
    return "\n".join(lines)
