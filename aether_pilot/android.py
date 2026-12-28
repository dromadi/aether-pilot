"""Android ADB Pilot backend for Aether Pilot (inspired by Freedive).

Captures screenshots via `adb exec-out screencap -p` and sends touch/swipe/text
events via `adb shell input`, allowing Aether Pilot to control a connected
Android phone over USB or Wi-Fi ADB using the exact same AI engine.
"""

from __future__ import annotations

import io
import subprocess
from typing import Optional

from PIL import Image

from aether_pilot.screen import MonitorBounds, ScreenCapture, ScreenFrame


class AndroidADBError(RuntimeError):
    """Raised when an ADB command fails or no Android device is connected."""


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
}


def _adb_base(serial: str = "") -> list[str]:
    cmd = ["adb"]
    if serial.strip():
        cmd.extend(["-s", serial.strip()])
    return cmd


class AndroidScreenCapture(ScreenCapture):
    """Captures the screen of an ADB-connected Android device."""

    def __init__(
        self,
        serial: str = "",
        max_width: int = 720,
        jpeg_quality: int = 75,
    ) -> None:
        super().__init__(monitor_index=1, max_width=max_width, jpeg_quality=jpeg_quality)
        self.serial = serial

    def capture(self) -> ScreenFrame:
        cmd = _adb_base(self.serial) + ["exec-out", "screencap", "-p"]
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=15, check=False)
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
        self.serial = serial
        self._last_pos = (0, 0)

    def _run_shell(self, *args: str) -> None:
        cmd = _adb_base(self.serial) + ["shell", *args]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15, check=False)
        if proc.returncode != 0:
            raise AndroidADBError(f"ADB command failed ({' '.join(args)}): {proc.stderr.strip()}")

    def position(self) -> tuple[int, int]:
        return self._last_pos

    def move_to(self, x: int, y: int, duration: float) -> None:  # noqa: ARG002
        self._last_pos = (x, y)

    def click(
        self,
        x: int,
        y: int,
        clicks: int = 1,
        button: str = "left",  # noqa: ARG002
        duration: float = 0.0,  # noqa: ARG002
    ) -> None:
        self._last_pos = (x, y)
        for _ in range(max(1, clicks)):
            self._run_shell("input", "tap", str(x), str(y))

    def drag(self, sx: int, sy: int, ex: int, ey: int, duration: float) -> None:
        ms = max(150, int(duration * 1000))
        self._last_pos = (ex, ey)
        self._run_shell("input", "swipe", str(sx), str(sy), str(ex), str(ey), str(ms))

    def write(self, text: str, interval: float) -> None:  # noqa: ARG002
        # Escape spaces for Android `input text`
        escaped = text.replace(" ", "%s").replace("&", r"\&")
        self._run_shell("input", "text", escaped)

    def press(self, key: str) -> None:
        code = _ANDROID_KEYCODES.get(key.lower().strip(), key)
        self._run_shell("input", "keyevent", str(code))

    def hotkey(self, keys: list[str]) -> None:
        # Map common hotkeys to Android equivalents
        lower = {k.lower().strip() for k in keys}
        if "back" in lower or ("alt" in lower and "left" in lower):
            self.press("back")
        elif "home" in lower:
            self.press("home")
        elif keys:
            self.press(keys[-1])

    def scroll(self, direction: str, amount: int, x: Optional[int], y: Optional[int]) -> None:
        cx = x if x is not None else 500
        cy = y if y is not None else 1000
        delta = max(200, min(800, abs(amount)))
        if direction == "down":
            self.drag(cx, cy + delta // 2, cx, max(50, cy - delta // 2), 0.3)
        elif direction == "up":
            self.drag(cx, max(50, cy - delta // 2), cx, cy + delta // 2, 0.3)
        elif direction == "left":
            self.drag(cx + delta // 2, cy, max(50, cx - delta // 2), cy, 0.3)
        elif direction == "right":
            self.drag(max(50, cx - delta // 2), cy, cx + delta // 2, cy, 0.3)
