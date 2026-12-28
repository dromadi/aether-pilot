"""Generate Aether Pilot desktop application icons (.png, .ico, and macOS .icns)."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

from PIL import Image, ImageDraw


def _render_orb_icon(size: int = 512) -> Image.Image:
    """Render the dark-slate + glowing cyan orb Aether Pilot icon."""
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)

    pad = round(size * 0.04)
    # Outer dark-slate circle
    draw.ellipse((pad, pad, size - pad, size - pad), fill=(15, 23, 42, 245))

    # Cyan ring
    ring_pad = round(size * 0.14)
    ring_width = max(4, round(size * 0.045))
    draw.ellipse(
        (ring_pad, ring_pad, size - ring_pad, size - ring_pad),
        outline=(56, 189, 248, 255),
        width=ring_width,
    )

    # Inner translucent glow
    glow_pad = round(size * 0.24)
    draw.ellipse(
        (glow_pad, glow_pad, size - glow_pad, size - glow_pad),
        fill=(14, 165, 233, 110),
    )

    # Bright core orb
    core_pad = round(size * 0.34)
    draw.ellipse(
        (core_pad, core_pad, size - core_pad, size - core_pad),
        fill=(125, 211, 252, 255),
    )
    return img


def generate_icons(output_dir: Optional[Path] = None) -> dict[str, Path]:
    """Generate icon.png, icon.ico, and (on macOS with iconutil) icon.icns."""
    target_dir = output_dir or (Path(__file__).resolve().parent / "assets")
    target_dir.mkdir(parents=True, exist_ok=True)

    master = _render_orb_icon(512)
    outputs: dict[str, Path] = {}

    png_path = target_dir / "icon.png"
    master.resize((256, 256), Image.Resampling.LANCZOS).save(png_path, format="PNG")
    outputs["png"] = png_path

    ico_path = target_dir / "icon.ico"
    ico_sizes = [(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)]
    master.save(ico_path, format="ICO", sizes=ico_sizes)
    outputs["ico"] = ico_path

    if sys.platform == "darwin" and shutil.which("iconutil"):
        iconset_dir = target_dir / "icon.iconset"
        if iconset_dir.exists():
            shutil.rmtree(iconset_dir)
        iconset_dir.mkdir(parents=True, exist_ok=True)
        for px in (16, 32, 128, 256, 512):
            master.resize((px, px), Image.Resampling.LANCZOS).save(
                iconset_dir / f"icon_{px}x{px}.png", format="PNG"
            )
            if px <= 256:
                master.resize((px * 2, px * 2), Image.Resampling.LANCZOS).save(
                    iconset_dir / f"icon_{px}x{px}@2x.png", format="PNG"
                )
        icns_path = target_dir / "icon.icns"
        proc = subprocess.run(
            ["iconutil", "-c", "icns", str(iconset_dir), "-o", str(icns_path)],
            capture_output=True,
            text=True,
            check=False,
        )
        shutil.rmtree(iconset_dir, ignore_errors=True)
        if proc.returncode == 0 and icns_path.exists():
            outputs["icns"] = icns_path

    return outputs


def main() -> int:
    generated = generate_icons()
    for kind, path in generated.items():
        print(f"Generated {kind}: {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
