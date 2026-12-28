"""Fast cross-platform screen capture, HiDPI coordinate mapping & perceptual diffing."""

from __future__ import annotations

import base64
import hashlib
import io
from dataclasses import dataclass
from typing import Optional

from PIL import Image, ImageChops

from aether_pilot.platform_utils import import_pyautogui


@dataclass(frozen=True)
class MonitorBounds:
    """Monitor geometry supporting HiDPI / Retina logical-vs-physical scaling."""

    left: int
    top: int
    width: int
    height: int
    logical_width: Optional[int] = None
    logical_height: Optional[int] = None

    @property
    def target_width(self) -> int:
        return self.logical_width if (self.logical_width and self.logical_width > 0) else self.width

    @property
    def target_height(self) -> int:
        return self.logical_height if (self.logical_height and self.logical_height > 0) else self.height

    def norm_to_pixel(self, x_norm: int, y_norm: int) -> tuple[int, int]:
        """Convert normalized 0..1000 coordinates to logical desktop input coordinates."""
        px = self.left + round((max(0, min(1000, x_norm)) / 1000.0) * self.target_width)
        py = self.top + round((max(0, min(1000, y_norm)) / 1000.0) * self.target_height)
        return px, py

    def pixel_to_norm(self, px: int, py: int) -> tuple[int, int]:
        """Convert logical desktop input coordinates to normalized 0..1000 coordinates."""
        tw, th = self.target_width, self.target_height
        if tw <= 0 or th <= 0:
            return 0, 0
        nx = round(((px - self.left) / tw) * 1000.0)
        ny = round(((py - self.top) / th) * 1000.0)
        return max(0, min(1000, nx)), max(0, min(1000, ny))


def compute_dhash(img: Image.Image, hash_size: int = 8) -> int:
    """Compute a fast 64-bit perceptual difference hash (dHash) of a PIL image."""
    gray = img.convert("L").resize((hash_size + 1, hash_size), Image.Resampling.BILINEAR)
    pixels = gray.tobytes()
    bits = 0
    for row in range(hash_size):
        offset = row * (hash_size + 1)
        for col in range(hash_size):
            bits = (bits << 1) | (1 if pixels[offset + col] > pixels[offset + col + 1] else 0)
    return bits


def visibly_different(before: Image.Image, after: Image.Image) -> bool:
    """Compare two small grayscale thumbnails, ignoring anything as narrow as a blinking caret."""
    if before.size != after.size:
        return True
    box = ImageChops.difference(before, after).point(lambda d: 255 if d > 12 else 0).getbbox()
    return box is not None and (box[2] - box[0] >= 3 or box[3] - box[1] >= 6)


def hamming_distance(h1: int, h2: int) -> int:
    """Count differing bits between two 64-bit perceptual hashes."""
    return (h1 ^ h2).bit_count()


@dataclass(frozen=True)
class ScreenFrame:
    """A captured, resized screenshot ready for multimodal LLM consumption."""

    jpeg_bytes: bytes
    width: int
    height: int
    monitor: MonitorBounds
    sha256: str
    dhash: int = 0
    changed_from_previous: bool = True

    @property
    def base64_jpeg(self) -> str:
        return base64.b64encode(self.jpeg_bytes).decode("ascii")

    @property
    def data_url(self) -> str:
        return f"data:image/jpeg;base64,{self.base64_jpeg}"


class ScreenCapture:
    """High-speed screen capture powered by mss + Pillow with HiDPI & perceptual diff support."""

    def __init__(
        self,
        monitor_index: int = 1,
        max_width: int = 1280,
        jpeg_quality: int = 75,
        dhash_threshold: int = 2,
    ) -> None:
        self.monitor_index = monitor_index
        self.max_width = max_width
        self.jpeg_quality = jpeg_quality
        self.dhash_threshold = dhash_threshold
        self._prev_hash: Optional[str] = None
        self._last_hash: Optional[str] = None
        self._prev_dhash: Optional[int] = None
        self._last_dhash: Optional[int] = None
        self._last_thumb: Optional[Image.Image] = None

    @staticmethod
    def list_monitors() -> list[MonitorBounds]:
        """Return available desktop monitors (1-indexed physical list)."""
        import mss

        with mss.mss() as sct:
            out: list[MonitorBounds] = []
            for raw_mon in sct.monitors[1:]:
                out.append(
                    MonitorBounds(
                        left=int(raw_mon["left"]),
                        top=int(raw_mon["top"]),
                        width=int(raw_mon["width"]),
                        height=int(raw_mon["height"]),
                    )
                )
            return out

    @staticmethod
    def _detect_logical_primary_size() -> Optional[tuple[int, int]]:
        """Query OS logical primary screen size to compensate for Retina/HiDPI scaling."""
        try:
            pyautogui = import_pyautogui()

            sz = pyautogui.size()
            if sz.width > 0 and sz.height > 0:
                return int(sz.width), int(sz.height)
        except Exception:
            pass
        return None

    def capture(self) -> ScreenFrame:
        """Capture the active monitor and return a compressed ScreenFrame."""
        import mss  # Lazy import so headless environments can import this module

        with mss.mss() as sct:
            monitors = sct.monitors
            idx = self.monitor_index if 1 <= self.monitor_index < len(monitors) else 1
            raw_mon = monitors[idx]
            logical_w: Optional[int] = None
            logical_h: Optional[int] = None
            # pyautogui reports the primary display, which always sits at the origin
            if int(raw_mon["left"]) == 0 and int(raw_mon["top"]) == 0:
                logical = self._detect_logical_primary_size()
                if logical is not None:
                    logical_w, logical_h = logical

            bounds = MonitorBounds(
                left=int(raw_mon["left"]),
                top=int(raw_mon["top"]),
                width=int(raw_mon["width"]),
                height=int(raw_mon["height"]),
                logical_width=logical_w,
                logical_height=logical_h,
            )
            shot = sct.grab(raw_mon)
            img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

        return self.encode_image(img, bounds)

    def encode_image(self, img: Image.Image, bounds: MonitorBounds) -> ScreenFrame:
        """Resize and JPEG-compress a PIL image into a ScreenFrame with perceptual diff."""
        if img.mode != "RGB":
            img = img.convert("RGB")

        if self.max_width > 0 and img.width > self.max_width:
            ratio = self.max_width / float(img.width)
            new_height = max(1, round(img.height * ratio))
            img = img.resize((self.max_width, new_height), Image.Resampling.LANCZOS)

        dhash_val = compute_dhash(img)
        thumb = img.convert("L").resize((160, 90), Image.Resampling.BOX)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=self.jpeg_quality, optimize=True)
        jpeg_bytes = buf.getvalue()
        digest = hashlib.sha256(jpeg_bytes).hexdigest()

        self._prev_hash = self._last_hash
        self._prev_dhash = self._last_dhash
        self._last_hash = digest
        self._last_dhash = dhash_val

        prev_thumb, self._last_thumb = self._last_thumb, thumb

        if self._prev_hash is None or self._prev_dhash is None or prev_thumb is None:
            changed = True
        else:
            # The coarse hash alone misses typed words and ticked boxes
            changed = digest != self._prev_hash and (
                hamming_distance(dhash_val, self._prev_dhash) > self.dhash_threshold
                or visibly_different(prev_thumb, thumb)
            )

        return ScreenFrame(
            jpeg_bytes=jpeg_bytes,
            width=img.width,
            height=img.height,
            monitor=bounds,
            sha256=digest,
            dhash=dhash_val,
            changed_from_previous=changed,
        )

    def has_changed(self, frame: ScreenFrame) -> bool:
        """Return True if `frame` visibly changed relative to the preceding capture."""
        if self._prev_hash is None:
            return True
        if frame.sha256 != self._last_hash:
            return True
        return frame.changed_from_previous
