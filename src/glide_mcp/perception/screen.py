"""Window/screen capture, ultra-fast CPU pixel-diffing, and continuous live screen monitor.

The LiveScreenMonitor streams lightweight 64x64 grayscale frames continuously in RAM
(~8 FPS, ~1-2% CPU) so batch checkpoints detect real-time visual changes immediately
without cold capture overhead or long fixed sleeps.
"""

from __future__ import annotations

import base64
import io
import threading
import time
from typing import Sequence

from PIL import Image

from glide_mcp.models import BoundingBox


def capture_compact_jpeg_base64(
    rect: BoundingBox,
    max_width: int = 1024,
    quality: int = 68,
) -> tuple[str, int, int, float]:
    """Capture a window/screen region and encode as compact downscaled JPEG base64.

    Designed for hybrid on-demand fallback (~350-500 vision tokens vs ~1,600 for 1080p PNG).
    Returns (base64_jpeg, out_width, out_height, total_ms).
    """
    t0 = time.perf_counter()
    img, _cap_ms = capture_window_region(rect)
    w, h = img.size
    if max_width > 0 and w > max_width:
        scale = max_width / float(w)
        new_size = (max_width, max(1, int(round(h * scale))))
        img = img.resize(new_size, Image.Resampling.BILINEAR)
        w, h = img.size

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=max(30, min(quality, 92)), optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    total_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return b64, w, h, total_ms


def capture_window_region(rect: BoundingBox) -> tuple[Image.Image, float]:
    """Capture a bounding box using mss (~5-15ms)."""
    if rect.width <= 0 or rect.height <= 0:
        raise ValueError(f"Invalid capture bounding box: {rect.to_compact()}")

    t0 = time.perf_counter()
    import mss

    monitor = {
        "left": rect.left,
        "top": rect.top,
        "width": rect.width,
        "height": rect.height,
    }
    with mss.MSS() as sct:
        shot = sct.grab(monitor)
        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return img, elapsed_ms


def compute_frame_diff(
    before: Image.Image,
    after: Image.Image,
    downsample_size: tuple[int, int] = (64, 64),
) -> tuple[float, float]:
    """Compute normalized mean pixel difference [0.0, 1.0] in ~1-2ms on CPU.

    Returns (diff_score, compute_ms).
    """
    t0 = time.perf_counter()
    b_small = before.convert("L").resize(downsample_size, Image.Resampling.BILINEAR)
    a_small = after.convert("L").resize(downsample_size, Image.Resampling.BILINEAR)

    b_bytes: Sequence[int] = b_small.tobytes()
    a_bytes: Sequence[int] = a_small.tobytes()

    total_pixels = len(b_bytes)
    if total_pixels == 0:
        return 0.0, 0.0

    abs_diff_sum = sum(abs(x - y) for x, y in zip(b_bytes, a_bytes))
    score = abs_diff_sum / (total_pixels * 255.0)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    return round(score, 6), elapsed_ms


class LiveScreenMonitor:
    """Continuous background low-CPU screen stream (~8 FPS) for real-time change detection."""

    def __init__(self, fps: float = 8.0, idle_fps: float = 2.0) -> None:
        self.fps = max(1.0, min(fps, 15.0))
        self.idle_fps = max(0.5, min(idle_fps, self.fps))
        self._active_mode = False
        self._paused = False
        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._latest_frame: bytes | None = None
        self._latest_ts: float = 0.0
        self._last_diff: float = 0.0
        self._frame_count: int = 0

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def stats(self) -> dict:
        with self._lock:
            return {
                "running": self._running,
                "fps_target": self.fps,
                "frames_captured": self._frame_count,
                "last_diff": round(self._last_diff, 5),
            }

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def set_active(self, active: bool) -> None:
        """Switch between high-FPS active mode (during UI_CHANGED batches) and low-CPU idle mode."""
        self._active_mode = active

    def set_paused(self, paused: bool) -> None:
        """Temporarily pause frame grabs during live typing so PIL never competes for the Python GIL."""
        self._paused = paused

    def stop(self) -> None:
        self._running = False

    def _loop(self) -> None:
        try:
            import mss

            with mss.MSS() as sct:
                mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
                while self._running:
                    if self._paused:
                        time.sleep(0.05)
                        continue
                    interval = 1.0 / (self.fps if self._active_mode else self.idle_fps)
                    t0 = time.perf_counter()
                    try:
                        shot = sct.grab(mon)
                        img = Image.frombytes("RGB", shot.size, shot.bgra, "raw", "BGRX")
                        # Fast 8x box-reduction before grayscale+64x64 resize (~4x less CPU)
                        small = (
                            img.reduce(8)
                            .convert("L")
                            .resize((64, 64), Image.Resampling.BILINEAR)
                            .tobytes()
                        )
                        with self._lock:
                            if self._latest_frame is not None:
                                diff = sum(abs(a - b) for a, b in zip(self._latest_frame, small)) / (
                                    len(small) * 255.0
                                )
                                self._last_diff = diff
                            self._latest_frame = small
                            self._latest_ts = time.time()
                            self._frame_count += 1
                    except Exception:
                        pass
                    spent = time.perf_counter() - t0
                    if spent < interval:
                        time.sleep(interval - spent)
        except Exception:
            self._running = False

    def wait_for_visual_change(self, threshold: float = 0.006, timeout_ms: float = 600.0) -> float:
        """Return as soon as the live stream detects a screen change (typically 30-80ms)."""
        with self._lock:
            baseline = self._latest_frame
        if baseline is None:
            return 0.0
        deadline = time.perf_counter() + (timeout_ms / 1000.0)
        best = 0.0
        while time.perf_counter() < deadline:
            with self._lock:
                cur = self._latest_frame
            if cur is not None and cur is not baseline:
                diff = sum(abs(a - b) for a, b in zip(baseline, cur)) / (len(baseline) * 255.0)
                if diff > best:
                    best = diff
                if diff >= threshold:
                    return round(diff, 6)
            time.sleep(0.025)
        return round(best, 6)
