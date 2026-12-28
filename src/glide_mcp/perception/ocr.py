"""Native Windows WinRT OCR fallback (~40-150ms on CPU, zero extra model downloads).

Uses Windows' built-in C++ `OcrEngine` (via modern `winrt-Windows.Media.Ocr` on Python 3.12+
or legacy `winsdk`) whenever UIA returns <3 elements (e.g. Excel's grid, Word's page canvas,
PDFs, Save As dialogs, or custom non-UIA apps) — returning exact `(x, y)` text boxes with
0 cloud vision tokens.
"""

from __future__ import annotations

import asyncio
import io
import sys
import time
from typing import Any

from PIL import Image

from glide_mcp.models import BoundingBox, UIElement, WindowInfo

_OCR_BACKEND: str | None = None  # "winrt" | "winsdk" | "none"


def _detect_ocr_backend() -> str:
    global _OCR_BACKEND
    if _OCR_BACKEND is not None:
        return _OCR_BACKEND
    if sys.platform != "win32":
        _OCR_BACKEND = "none"
        return _OCR_BACKEND
    try:
        import winrt.windows.graphics.imaging  # noqa: F401
        import winrt.windows.media.ocr  # noqa: F401
        import winrt.windows.storage.streams  # noqa: F401

        _OCR_BACKEND = "winrt"
        return _OCR_BACKEND
    except Exception:
        pass
    try:
        import winsdk.windows.graphics.imaging  # noqa: F401
        import winsdk.windows.media.ocr  # noqa: F401
        import winsdk.windows.storage.streams  # noqa: F401

        _OCR_BACKEND = "winsdk"
        return _OCR_BACKEND
    except Exception:
        _OCR_BACKEND = "none"
        return _OCR_BACKEND


def is_ocr_available() -> bool:
    """Return True only when Windows native WinRT OCR (`winrt` or `winsdk`) is importable."""
    return _detect_ocr_backend() != "none"


async def _run_winrt_ocr_async(img_bytes: bytes, backend: str) -> list[dict[str, Any]]:
    """Run Windows native WinRT OcrEngine over fast uncompressed BMP bytes."""
    if backend == "winrt":
        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage.streams import DataWriter, InMemoryRandomAccessStream
    else:
        from winsdk.windows.graphics.imaging import BitmapDecoder
        from winsdk.windows.media.ocr import OcrEngine
        from winsdk.windows.storage.streams import DataWriter, InMemoryRandomAccessStream

    stream = InMemoryRandomAccessStream()
    writer = DataWriter(stream.get_output_stream_at(0))
    writer.write_bytes(img_bytes)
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
    max_width: int = 1280,
) -> tuple[list[UIElement], float]:
    """Extract text UIElements with global screen coords from a window-cropped image."""
    t0 = time.perf_counter()
    backend = _detect_ocr_backend()
    if backend == "none":
        return [], 0.0

    # Downscale wide windows slightly so WinRT OCR stays ultra-fast (~40-140ms) and map coords back
    orig_w, orig_h = image.size
    scale_x = 1.0
    scale_y = 1.0
    work_img = image
    if max_width > 0 and orig_w > max_width:
        new_h = max(1, int(round(orig_h * (max_width / float(orig_w)))))
        work_img = image.resize((max_width, new_h), Image.Resampling.BILINEAR)
        scale_x = orig_w / float(max_width)
        scale_y = orig_h / float(new_h)

    # Uncompressed BMP encodes in ~2ms vs ~40ms for zlib PNG
    buf = io.BytesIO()
    work_img.save(buf, format="BMP")
    img_bytes = buf.getvalue()

    try:
        try:
            asyncio.get_running_loop()
            import concurrent.futures

            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                raw_lines = pool.submit(
                    asyncio.run, _run_winrt_ocr_async(img_bytes, backend)
                ).result(timeout=2.5)
        except RuntimeError:
            raw_lines = asyncio.run(_run_winrt_ocr_async(img_bytes, backend))
    except Exception:
        return [], round((time.perf_counter() - t0) * 1000.0, 2)

    elements: list[UIElement] = []
    for i, item in enumerate(raw_lines[:max_elements]):
        text = item.get("text", "").strip()
        if not text:
            continue
        bbox = BoundingBox(
            left=window.rect.left + int(round(item["left"] * scale_x)),
            top=window.rect.top + int(round(item["top"] * scale_y)),
            right=window.rect.left + int(round(item["right"] * scale_x)),
            bottom=window.rect.top + int(round(item["bottom"] * scale_y)),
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
