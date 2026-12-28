"""Native Windows WinRT OCR fallback (<50ms on CPU, zero extra model downloads).

Only runs on the cropped approved window image when UIA returns too few elements
(e.g. custom canvas apps, PDFs, or legacy non-UIA tools).
"""

from __future__ import annotations

import asyncio
import io
import sys
import time
from typing import Any

from PIL import Image

from glide_mcp.models import BoundingBox, UIElement, WindowInfo

_WINSDK_AVAILABLE: bool | None = None


def is_ocr_available() -> bool:
    """Return True only when Windows WinRT `winsdk` OCR is importable (cached once)."""
    global _WINSDK_AVAILABLE
    if _WINSDK_AVAILABLE is not None:
        return _WINSDK_AVAILABLE
    if sys.platform != "win32":
        _WINSDK_AVAILABLE = False
        return False
    try:
        import winsdk.windows.media.ocr  # noqa: F401

        _WINSDK_AVAILABLE = True
    except Exception:
        _WINSDK_AVAILABLE = False
    return _WINSDK_AVAILABLE


async def _run_winrt_ocr_async(png_bytes: bytes) -> list[dict[str, Any]]:
    """Run Windows native WinRT OcrEngine over PNG bytes."""
    from winsdk.windows.graphics.imaging import BitmapDecoder
    from winsdk.windows.media.ocr import OcrEngine
    from winsdk.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream.get_output_stream_at(0))
    writer.write_bytes(png_bytes)
    await writer.store_async()
    await writer.flush_async()
    stream.seek(0)

    decoder = await BitmapDecoder.create_async(stream)
    bitmap = await decoder.get_software_bitmap_async()
    engine = OcrEngine.try_create_from_user_profile_languages()
    if engine is None:
        return []

    result = await engine.recognize_async(bitmap)
    lines: list[dict[str, Any]] = []
    for line in result.lines:
        words = list(line.words)
        if not words:
            continue
        x1 = min(w.bounding_rect.x for w in words)
        y1 = min(w.bounding_rect.y for w in words)
        x2 = max(w.bounding_rect.x + w.bounding_rect.width for w in words)
        y2 = max(w.bounding_rect.y + w.bounding_rect.height for w in words)
        lines.append(
            {
                "text": line.text.strip(),
                "left": int(x1),
                "top": int(y1),
                "right": int(x2),
                "bottom": int(y2),
            }
        )
    return lines


def extract_ocr_elements(
    image: Image.Image,
    window: WindowInfo,
    start_index: int = 1,
    max_elements: int = 60,
) -> tuple[list[UIElement], float]:
    """Extract text UIElements with global screen coords from a window-cropped image."""
    t0 = time.perf_counter()
    if not is_ocr_available():
        return [], 0.0

    buf = io.BytesIO()
    image.save(buf, format="PNG")
    png_bytes = buf.getvalue()

    try:
        try:
            loop = asyncio.get_running_loop()
            # If already inside an event loop, run in a dedicated thread loop
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                raw_lines = pool.submit(asyncio.run, _run_winrt_ocr_async(png_bytes)).result(
                    timeout=3.0
                )
        except RuntimeError:
            raw_lines = asyncio.run(_run_winrt_ocr_async(png_bytes))
    except Exception:
        return [], round((time.perf_counter() - t0) * 1000.0, 2)

    elements: list[UIElement] = []
    for i, item in enumerate(raw_lines[:max_elements]):
        text = item.get("text", "").strip()
        if not text:
            continue
        bbox = BoundingBox(
            left=window.rect.left + item["left"],
            top=window.rect.top + item["top"],
            right=window.rect.left + item["right"],
            bottom=window.rect.top + item["bottom"],
        )
        elements.append(
            UIElement(
                id=f"e{start_index + i}",
                role="OCRText",
                name=text,
                bbox=bbox,
                enabled=True,
                source="ocr",
            )
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return elements, elapsed_ms
