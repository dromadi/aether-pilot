"""Android ADB Pilot backend for Aether Pilot (inspired by Freedive).

Captures screenshots via `adb exec-out screencap -p` and sends touch/swipe/text
events via `adb shell input`, with strict shell-injection sanitization.
"""

from __future__ import annotations

import io
import re
import subprocess
from typing import Optional

from PIL import Image

from aether_pilot.actions import canonical_key
from aether_pilot.platform_utils import child_env, windows_no_window_kwargs
from aether_pilot.screen import MonitorBounds, ScreenCapture, ScreenFrame


class AndroidADBError(RuntimeError):
    """Raised when an ADB command fails or no Android device is connected."""


_SERIAL_RE = re.compile(r"^[A-Za-z0-9._:\-]+$")

# Characters interpreted specially by Android's `/system/bin/sh` when passed to `adb shell`
_ADB_SHELL_UNSAFE_CHARS = set('\\"\'`$&|;<>()*?~#![]{}')

_ANDROID_KEYCODES = {
    "enter": "66",
    "backspace": "67",
    "delete": "67",
    "tab": "61",
    "escape": "111",
    "esc": "111",
    "back": "4",
    "home": "3",
    "space": "62",
    "up": "19",
    "down": "20",
    "left": "21",
    "right": "22",
    "paste": "279",
    "volume_up": "24",
    "volume_down": "25",
    "power": "26",
    "menu": "82",
    "recents": "187",
    "app_switch": "187",
    **{str(digit): str(7 + digit) for digit in range(10)},  # a bare "5" would be the CALL key
    **{chr(ord("a") + n): str(29 + n) for n in range(26)},
}


def validate_android_serial(serial: str) -> str:
    cleaned = serial.strip()
    if not cleaned:
        return ""
    if cleaned.startswith("-") or not _SERIAL_RE.match(cleaned):
        raise AndroidADBError(f"Invalid Android ADB serial identifier: {serial!r}")
    return cleaned


def sanitize_adb_input_text(text: str) -> str:
    """Safely encode text for `adb shell input text` without remote shell injection."""
    # Strip newlines/tabs that break `input text`
    cleaned = text.replace("\r\n", " ").replace("\n", " ").replace("\t", " ")
    out: list[str] = []
    for ch in cleaned:
        if ch == " ":
            out.append("%s")
        elif ch in _ADB_SHELL_UNSAFE_CHARS:
            out.append("\\" + ch)
        elif ord(ch) < 32:
            continue
        else:
            out.append(ch)
    return "".join(out)


def _adb_base(serial: str = "") -> list[str]:
    cmd = ["adb"]
    valid_serial = validate_android_serial(serial)
    if valid_serial:
        cmd.extend(["-s", valid_serial])
    return cmd


class AndroidScreenCapture(ScreenCapture):
    """Captures the screen of an ADB-connected Android device."""

    peek = None  # every look takes a full screenshot over USB

    def __init__(
        self,
        serial: str = "",
        max_width: int = 720,
        jpeg_quality: int = 75,
    ) -> None:
        super().__init__(monitor_index=1, max_width=max_width, jpeg_quality=jpeg_quality)
        self.serial = validate_android_serial(serial)

    def capture(self) -> ScreenFrame:
        cmd = _adb_base(self.serial) + ["exec-out", "screencap", "-p"]
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                timeout=15,
                check=False,
                env=child_env(),
                **windows_no_window_kwargs(),
            )
        except FileNotFoundError as exc:
            raise AndroidADBError(
                "Android 'adb' binary not found on PATH. Install Android Platform Tools."
            ) from exc

        if proc.returncode != 0 or not proc.stdout:
            err = proc.stderr.decode("utf-8", errors="ignore").strip()
            raise AndroidADBError(f"ADB screencap failed: {err or 'no device connected'}")

        img = Image.open(io.BytesIO(proc.stdout))
        bounds = MonitorBounds(left=0, top=0, width=img.width, height=img.height)
        return self.encode_image(img, bounds)


class AndroidInputBackend:
    """Implements InputBackend using `adb shell input` for Android devices."""

    def __init__(self, serial: str = "") -> None:
        self.serial = validate_android_serial(serial)
        self._last_pos = (0, 0)

    def _run_shell(self, *args: str) -> None:
        cmd = _adb_base(self.serial) + ["shell", *args]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            env=child_env(),
            **windows_no_window_kwargs(),
        )
        if proc.returncode != 0:
            raise AndroidADBError(f"ADB command failed ({' '.join(args)}): {proc.stderr.strip()}")

    def position(self) -> tuple[int, int]:
        return self._last_pos

    def move_to(self, x: int, y: int, duration: float) -> None:  # noqa: ARG002
        self._last_pos = (int(x), int(y))

    def click(
        self,
        x: int,
        y: int,
        clicks: int = 1,
        button: str = "left",  # noqa: ARG002
        duration: float = 0.0,  # noqa: ARG002
    ) -> None:
        ix, iy = int(x), int(y)
        self._last_pos = (ix, iy)
        for _ in range(max(1, clicks)):
            self._run_shell("input", "tap", str(ix), str(iy))

    def long_press(self, x: int, y: int, duration: float = 0.8) -> None:
        ix, iy = int(x), int(y)
        ms = max(250, int(duration * 1000))
        self._last_pos = (ix, iy)
        self._run_shell("input", "swipe", str(ix), str(iy), str(ix), str(iy), str(ms))

    def drag(self, sx: int, sy: int, ex: int, ey: int, duration: float) -> None:
        ms = max(150, int(duration * 1000))
        self._last_pos = (int(ex), int(ey))
        self._run_shell(
            "input",
            "swipe",
            str(int(sx)),
            str(int(sy)),
            str(int(ex)),
            str(int(ey)),
            str(ms),
        )

    def write(self, text: str, interval: float) -> None:  # noqa: ARG002
        if not text:
            return
        escaped = sanitize_adb_input_text(text)
        if escaped:
            self._run_shell("input", "text", escaped)

    def clear_text(self) -> None:
        """Clear the focused field (`adb input` has no portable select-all shortcut)."""
        self._run_shell("input", "keyevent", "123")  # KEYCODE_MOVE_END
        self._run_shell("input", "keyevent", *(["67"] * 120))

    def set_clipboard(self, text: str) -> bool:  # noqa: ARG002
        return False

    def press(self, key: str) -> None:
        cleaned = canonical_key(key)
        code = _ANDROID_KEYCODES.get(cleaned)
        if code is None:
            if cleaned.isdigit():
                code = cleaned
            elif re.match(r"^KEYCODE_[A-Z0-9_]+$", key.strip().upper()):
                code = key.strip().upper()
            else:
                raise AndroidADBError(f"Unsupported Android keyevent: {key!r}")
        self._run_shell("input", "keyevent", code)

    def hotkey(self, keys: list[str]) -> None:
        lower = {k.lower().strip() for k in keys}
        if "back" in lower or ("alt" in lower and "left" in lower):
            self.press("back")
        elif "home" in lower:
            self.press("home")
        elif len(keys) == 1:
            self.press(keys[0])
        elif lower in ({"ctrl", "v"}, {"command", "v"}):
            self.press("paste")
        elif keys:
            raise AndroidADBError(f"Key combinations are not available on Android: {'+'.join(keys)}")

    def scroll(self, direction: str, amount: int, x: Optional[int], y: Optional[int]) -> None:
        cx = int(x) if x is not None else 500
        cy = int(y) if y is not None else 1000
        delta = max(200, min(800, abs(int(amount))))
        if direction == "down":
            self.drag(cx, cy + delta // 2, cx, max(50, cy - delta // 2), 0.3)
        elif direction == "up":
            self.drag(cx, max(50, cy - delta // 2), cx, cy + delta // 2, 0.3)
        elif direction == "right":  # like "down": the finger moves the opposite way
            self.drag(cx + delta // 2, cy, max(50, cx - delta // 2), cy, 0.3)
        elif direction == "left":
            self.drag(max(50, cx - delta // 2), cy, cx + delta // 2, cy, 0.3)
