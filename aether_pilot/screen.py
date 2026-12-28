"""Fast cross-platform screen capture & coordinate mapping for Aether Pilot."""

from __future__ import annotations

import base64
import hashlib
import io
from dataclasses import dataclass
from typing import Optional

from PIL import Image


@dataclass(frozen=True)
class MonitorBounds:
    left: int
    top: int
    width: int
    height: int

    def norm_to_pixel(self, x_norm: int, y_norm: int) -> tuple[int, int]:
        """Convert normalized 0..1000 coordinates to absolute desktop pixels."""
        px = self.left + round((max(0, min(1000, x_norm)) / 1000.0) * self.width)
        py = self.top + round((max(0, min(1000, y_norm)) / 1000.0) * self.height)
        return px, py

    def pixel_to_norm(self, px: int, py: int) -> tuple[int, int]:
        """Convert absolute desktop pixels to normalized 0..1000 coordinates."""
        if self.width <= 0 or self.height <= 0:
            return 0, 0
        nx = round(((px - self.left) / self.width) * 1000.0)
        ny = round(((py - self.top) / self.height) * 1000.0)
        return max(0, min(1000, nx)), max(0, min(1000, ny))


@dataclass(frozen=True)
class ScreenFrame:
    """A captured, resized screenshot ready for multimodal LLM consumption."""

    jpeg_bytes: bytes
    width: int
    height: int
    monitor: MonitorBounds
    sha256: str

    @property
    def base64_jpeg(self) -> str:
        return base64.b64encode(self.jpeg_bytes).decode("ascii")

    @property
    def data_url(self) -> str:
        return f"data:image/jpeg;base64,{self.base64_jpeg}"


class ScreenCapture:
    """High-speed screen capture powered by mss + Pillow."""

    def __init__(
        self,
        monitor_index: int = 1,
        max_width: int = 1280,
        jpeg_quality: int = 75,
    ) -> None:
        self.monitor_index = monitor_index
        self.max_width = max_width
        self.jpeg_quality = jpeg_quality
        self._last_hash: Optional[str] = None

    def capture(self) -> ScreenFrame:
        """Capture the active monitor and return a compressed ScreenFrame."""
        import mss  # Lazy import so headless environments can import this module

        with mss.mss() as sct:
            monitors = sct.monitors
            idx = self.monitor_index if 0 <= self.monitor_index < len(monitors) else 1
            raw_mon = monitors[idx]
            bounds = MonitorBounds(
                left=int(raw_mon["left"]),
                top=int(raw_mon["top"]),
                width=int(raw_mon["width"]),
                height=int(raw_mon["height"]),
            )
            shot = sct.grab(raw_mon)
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

        return self.encode_image(img, bounds)

    def encode_image(self, img: Image.Image, bounds: MonitorBounds) -> ScreenFrame:
        """Resize and JPEG-compress a PIL image into a ScreenFrame."""
        if img.mode != "RGB":
            img = img.convert("RGB")

        if self.max_width > 0 and img.width > self.max_width:
            ratio = self.max_width / float(img.width)
            new_height = max(1, round(img.height * ratio))
            img = img.resize((self.max_width, new_height), Image.Resampling.LANCZOS)

        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.jpeg_quality, optimize=True)
        jpeg_bytes = buf.getvalue()
        digest = hashlib.sha256(jpeg_bytes).hexdigest()
        self._last_hash = digest

        return ScreenFrame(
            jpeg_bytes=jpeg_bytes,
            width=img.width,
            height=img.height,
            monitor=bounds,
            sha256=digest,
        )

    def has_changed(self, frame: ScreenFrame) -> bool:
        return frame.sha256 != self._last_hash
