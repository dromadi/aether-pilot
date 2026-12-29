"""Optional local screen OCR grounding engine for Aether Pilot.

Inspired by Valen-Team/open-skydive: extracts visible on-screen text labels with
normalized 0..1000 center coordinates `(x, y)` using local Tesseract CLI or
RapidOCR (if installed). Feeds sniper-accurate UI text coordinates to any VLM
without sending extra data to third parties.
"""

from __future__ import annotations

import csv
import io
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from aether_pilot.platform_utils import child_env, windows_no_window_kwargs


@dataclass(frozen=True)
class OCRTextElement:
    text: str
    x: int  # Normalized 0..1000 center X
    y: int  # Normalized 0..1000 center Y
    confidence: float = 1.0


def is_ocr_available() -> bool:
    """Return True if local `tesseract` CLI or `rapidocr_onnxruntime` is installed."""
    if shutil.which("tesseract") is not None:
        return True
    try:
        import rapidocr_onnxruntime  # noqa: F401

        return True
    except ImportError:
        return False


def extract_screen_ocr(jpeg_bytes: bytes, max_items: int = 45) -> list[OCRTextElement]:
    """Run fast local OCR on a screenshot JPEG and return normalized 0..1000 anchors."""
    if not jpeg_bytes:
        return []

    try:
        img = Image.open(io.BytesIO(jpeg_bytes))
        width, height = img.size
    except Exception:
        return []

    if width <= 0 or height <= 0:
        return []

    # 1. Prefer RapidOCR ONNX if installed (fast in-process inference)
    try:
        from rapidocr_onnxruntime import RapidOCR  # type: ignore[import-not-found]

        engine = _get_rapid_ocr(RapidOCR)
        result, _ = engine(jpeg_bytes)
        if not result:
            return []
        elements: list[OCRTextElement] = []
        for box, txt, score in result:
            cleaned = str(txt).strip()
            conf = float(score)
            if not cleaned or conf < 0.55:
                continue
            xs = [pt[0] for pt in box]
            ys = [pt[1] for pt in box]
            cx = round(((sum(xs) / len(xs)) / width) * 1000.0)
            cy = round(((sum(ys) / len(ys)) / height) * 1000.0)
            elements.append(
                OCRTextElement(
                    text=cleaned[:60],
                    x=max(0, min(1000, cx)),
                    y=max(0, min(1000, cy)),
                    confidence=conf,
                )
            )
            if len(elements) >= max_items:
                break
        return elements
    except ImportError:
        pass
    except Exception:
        return []

    # 2. Fallback to system `tesseract` TSV output if present on PATH
    tesseract_bin = shutil.which("tesseract")
    if tesseract_bin is None:
        return []

    with tempfile.NamedTemporaryFile(suffix=".jpg", delete=False) as tmp:
        tmp.write(jpeg_bytes)
        tmp_path = Path(tmp.name)

    try:
        proc = subprocess.run(
            [tesseract_bin, str(tmp_path), "stdout", "--psm", "11", "tsv"],
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
            env=child_env(),
            **windows_no_window_kwargs(),
        )
        if proc.returncode != 0 or not proc.stdout:
            return []
        return parse_tesseract_tsv(proc.stdout, width=width, height=height, max_items=max_items)
    except Exception:
        return []
    finally:
        tmp_path.unlink(missing_ok=True)


_RAPID_OCR_INSTANCE = None


def _get_rapid_ocr(cls):
    global _RAPID_OCR_INSTANCE
    if _RAPID_OCR_INSTANCE is None:
        _RAPID_OCR_INSTANCE = cls()
    return _RAPID_OCR_INSTANCE


def parse_tesseract_tsv(
    tsv_text: str,
    width: int,
    height: int,
    max_items: int = 45,
) -> list[OCRTextElement]:
    """Parse Tesseract TSV output into normalized 0..1000 OCRTextElements."""
    if width <= 0 or height <= 0 or not tsv_text.strip():
        return []

    elements: list[OCRTextElement] = []
    reader = csv.DictReader(io.StringIO(tsv_text), delimiter="\t", quoting=csv.QUOTE_NONE)
    for row in reader:
        txt = (row.get("text") or "").strip()
        if not txt or len(txt) < 2:
            continue
        try:
            conf = float(row.get("conf") or -1)
            if conf < 55.0:
                continue
            left = int(row.get("left") or 0)
            top = int(row.get("top") or 0)
            w = int(row.get("width") or 0)
            h = int(row.get("height") or 0)
        except ValueError:
            continue

        cx = round(((left + w / 2.0) / width) * 1000.0)
        cy = round(((top + h / 2.0) / height) * 1000.0)
        elements.append(
            OCRTextElement(
                text=txt[:60],
                x=max(0, min(1000, cx)),
                y=max(0, min(1000, cy)),
                confidence=round(conf / 100.0, 2),
            )
        )
        if len(elements) >= max_items:
            break
    return elements


def format_ocr_elements_for_prompt(elements: list[OCRTextElement]) -> str:
    """Format OCR anchors concisely for inclusion in the VLM user prompt."""
    if not elements:
        return ""
    items = [f'"{el.text}"@({el.x},{el.y})' for el in elements]
    return "LOCAL OCR TEXT ANCHORS (exact normalized centers): " + ", ".join(items)
