"""Click-through transparent PySide6 Teaching Mode Animated Pointer Overlay.

Studio-grade, 60 FPS animated curved Bezier pointer + luminous focus halo + frosted
obsidian glass callout card pointing directly at the active Teach Mode button/control.

Smart Auto-Dismiss (never hovers over stale content):
- Instantly fades out if the USER scrolls the mouse wheel (`WM_MOUSEWHEEL` / `WM_MOUSEHWHEEL`).
- Instantly fades out if the USER clicks outside the glideX Floating Bar (e.g. clicked the button).
- Instantly clears if the target window changes title (new tab / navigation), moves, resizes,
  minimizes, or loses focus.
- 100% passive & OS-level click-through (`WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE`).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import math
import sys
import threading
import time
from typing import Callable

from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
    QPolygonF,
    QRadialGradient,
)
from PySide6.QtWidgets import QApplication, QWidget

from glide_mcp.models import TeachStep
from glide_mcp.perception.hittest import relocate_element_in_window

IS_WINDOWS = sys.platform == "win32"

_WH_MOUSE_LL = 14
_WM_QUIT = 0x0012
_WM_LBUTTONDOWN = 0x0201
_WM_RBUTTONDOWN = 0x0204
_WM_MOUSEWHEEL = 0x020A
_WM_MOUSEHWHEEL = 0x020E
_LLMHF_INJECTED = 0x00000001
_LLMHF_LOWER_IL_INJECTED = 0x00000002
_GA_ROOT = 2


def _apply_win32_click_through(hwnd: int) -> None:
    """Ensure true OS-level click-through via WS_EX_LAYERED | WS_EX_TRANSPARENT."""
    if not IS_WINDOWS or not hwnd:
        return
    try:
        user32 = ctypes.windll.user32
        gwl_exstyle = -20
        ws_ex_layered = 0x00080000
        ws_ex_transparent = 0x00000020
        ws_ex_toolwindow = 0x00000080
        ws_ex_noactivate = 0x08000000
        style = user32.GetWindowLongW(hwnd, gwl_exstyle)
        user32.SetWindowLongW(
            hwnd,
            gwl_exstyle,
            style | ws_ex_layered | ws_ex_transparent | ws_ex_toolwindow | ws_ex_noactivate,
        )
    except Exception:
        pass


def _get_window_title_and_rect(hwnd: int) -> tuple[str, tuple[int, int, int, int] | None]:
    """Fast (<0.05ms) Win32 read of a window's current title and screen rect."""
    if not IS_WINDOWS or not hwnd:
        return "", None
    try:
        u32 = ctypes.windll.user32
        if not u32.IsWindow(hwnd):
            return "", None
        length = u32.GetWindowTextLengthW(hwnd)
        buf = ctypes.create_unicode_buffer(length + 1)
        u32.GetWindowTextW(hwnd, buf, length + 1)
        rect = wt.RECT()
        if not u32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return buf.value, None
        return buf.value, (int(rect.left), int(rect.top), int(rect.right), int(rect.bottom))
    except Exception:
        return "", None


class _PassiveMouseActivityWatcher:
    """100% passive (non-blocking) WH_MOUSE_LL watcher that dismisses stale Teach arrows
    the instant the user scrolls their mouse wheel or clicks outside the glideX bar."""

    def __init__(self, on_dismiss: Callable[[], None]) -> None:
        self._on_dismiss = on_dismiss
        self._lock = threading.Lock()
        self._active = False
        self._bar_hwnd = 0
        self._thread_id = 0
        self._thread: threading.Thread | None = None

    def start(self, bar_hwnd: int = 0) -> None:
        if not IS_WINDOWS:
            return
        with self._lock:
            self._bar_hwnd = int(bar_hwnd or 0)
            if self._active:
                return
            self._active = True
            self._thread = threading.Thread(target=self._run, daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            tid = self._thread_id
            self._active = False
            self._thread_id = 0
        if IS_WINDOWS and tid:
            try:
                ctypes.windll.user32.PostThreadMessageW(tid, _WM_QUIT, 0, 0)
            except Exception:
                pass

    def _run(self) -> None:
        u32 = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        LRESULT = ctypes.c_ssize_t
        HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)

        class _MSLL(ctypes.Structure):
            _fields_ = [
                ("pt", wt.POINT),
                ("mouseData", wt.DWORD),
                ("flags", wt.DWORD),
                ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
            ]

        u32.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wt.HINSTANCE, wt.DWORD]
        u32.SetWindowsHookExW.restype = wt.HHOOK
        u32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
        u32.CallNextHookEx.restype = LRESULT
        u32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
        u32.UnhookWindowsHookEx.restype = wt.BOOL
        u32.GetWindowRect.argtypes = [wt.HWND, ctypes.POINTER(wt.RECT)]
        u32.GetWindowRect.restype = wt.BOOL

        self._thread_id = int(k32.GetCurrentThreadId())
        hook = None

        def _is_point_in_bar(px: int, py: int) -> bool:
            if not self._bar_hwnd:
                return False
            r = wt.RECT()
            if u32.GetWindowRect(self._bar_hwnd, ctypes.byref(r)):
                return r.left <= px <= r.right and r.top <= py <= r.bottom
            return False

        def _proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param and w_param in (
                _WM_MOUSEWHEEL,
                _WM_MOUSEHWHEEL,
                _WM_LBUTTONDOWN,
                _WM_RBUTTONDOWN,
            ):
                try:
                    info = ctypes.cast(l_param, ctypes.POINTER(_MSLL)).contents
                    # Ignore synthetic events injected by glideX itself (e.g. sticky-header nudge)
                    if int(info.flags) & (_LLMHF_INJECTED | _LLMHF_LOWER_IL_INJECTED):
                        return u32.CallNextHookEx(hook, n_code, w_param, l_param)
                    if not _is_point_in_bar(int(info.pt.x), int(info.pt.y)):
                        self._on_dismiss()
                except Exception:
                    pass
            return u32.CallNextHookEx(hook, n_code, w_param, l_param)

        cb = HOOKPROC(_proc)
        try:
            hook = u32.SetWindowsHookExW(_WH_MOUSE_LL, cb, None, 0)
            msg = wt.MSG()
            while self._active:
                ret = u32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                u32.TranslateMessage(ctypes.byref(msg))
                u32.DispatchMessageW(ctypes.byref(msg))
        finally:
            if hook:
                u32.UnhookWindowsHookEx(hook)
            with self._lock:
                self._active = False
                self._thread_id = 0


class TeachOverlayWindow(QWidget):
    """Full-desktop click-through transparent overlay with smooth 60 FPS curved pointer arrows."""

    _dismiss_requested = Signal(int)

    def __init__(self) -> None:
        super().__init__(None)
        self.setWindowTitle("glideX Teach Overlay")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
            | Qt.WindowType.WindowTransparentForInput
            | Qt.WindowType.WindowDoesNotAcceptFocus
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating, True)

        self._steps: list[TeachStep] = []
        self._step_gen: int = 0
        self._target_hwnd: int = 0
        self._target_initial_title: str = ""
        self._target_initial_rect: tuple[int, int, int, int] | None = None
        self._bar_hwnd: int = 0
        self._anim_start: float = time.monotonic()
        self._fade_out_start: float | None = None
        self._max_idle_seconds: float = 25.0
        self._last_drift_check: float = 0.0
        self._drift_checking: bool = False

        self._timer = QTimer(self)
        self._timer.setInterval(16)  # ~60 FPS smooth pointer animation
        self._timer.timeout.connect(self._on_tick)

        self._dismiss_requested.connect(self._on_dismiss_for_gen)
        self._mouse_watcher = _PassiveMouseActivityWatcher(
            on_dismiss=lambda: self._dismiss_requested.emit(self._step_gen)
        )
        self._sync_virtual_geometry()

    def _on_dismiss_for_gen(self, gen: int) -> None:
        if gen == self._step_gen:
            self.fade_out_and_clear()

    def _sync_virtual_geometry(self) -> None:
        app = QApplication.instance()
        if app is not None and app.primaryScreen() is not None:
            geom = app.primaryScreen().virtualGeometry()
            self.setGeometry(geom)
        else:
            self.setGeometry(QRect(0, 0, 1920, 1080))

    @property
    def steps(self) -> list[TeachStep]:
        return list(self._steps)

    def set_steps(
        self,
        steps: list[TeachStep],
        target_hwnd: int = 0,
        bar_hwnd: int = 0,
    ) -> None:
        valid = [s for s in steps if s.bbox is not None]
        self._step_gen += 1
        self._steps = valid
        self._target_hwnd = int(target_hwnd or 0)
        self._bar_hwnd = int(bar_hwnd or 0)
        self._fade_out_start = None
        self._last_drift_check = 0.0
        if self._steps:
            self._target_initial_title, self._target_initial_rect = _get_window_title_and_rect(
                self._target_hwnd
            )
            self._anim_start = time.monotonic()
            self._sync_virtual_geometry()
            self.show()
            _apply_win32_click_through(int(self.winId()))
            self._mouse_watcher.start(bar_hwnd=self._bar_hwnd)
            if not self._timer.isActive():
                self._timer.start()
            self.update()
        else:
            self.clear_steps()

    def fade_out_and_clear(self) -> None:
        """Smoothly fade out the arrow over 160ms instead of snapping off abruptly."""
        if not self._steps or self._fade_out_start is not None:
            return
        self._mouse_watcher.stop()
        self._fade_out_start = time.monotonic()

    def clear_steps(self) -> None:
        self._step_gen += 1
        self._steps = []
        self._target_hwnd = 0
        self._fade_out_start = None
        self._mouse_watcher.stop()
        if self._timer.isActive():
            self._timer.stop()
        self.hide()
        self.update()

    def _on_tick(self) -> None:
        if not self._steps:
            self._timer.stop()
            self.hide()
            return

        now = time.monotonic()
        # Finish graceful fade-out
        if self._fade_out_start is not None:
            if (now - self._fade_out_start) >= 0.16:
                self.clear_steps()
                return
            self.update()
            return

        # Auto-fade if left untouched for 25s so arrows never linger abandoned
        if (now - self._anim_start) >= self._max_idle_seconds:
            self.fade_out_and_clear()
            return

        # Auto-dismiss if the target window navigated (title changed) or moved/resized
        if IS_WINDOWS and self._target_hwnd:
            cur_title, cur_rect = _get_window_title_and_rect(self._target_hwnd)
            if cur_rect is None:
                self.clear_steps()
                return
            if self._target_initial_title and cur_title != self._target_initial_title:
                self.fade_out_and_clear()
                return
            if self._target_initial_rect and cur_rect != self._target_initial_rect:
                self.fade_out_and_clear()
                return

        # Check every 220ms (after 0.65s smooth-scroll settle grace) if the target element
        # moved or scrolled off-screen (catches touchpad, scrollbar drag, PageDown/Space/Arrows!)
        if (
            IS_WINDOWS
            and self._target_hwnd
            and not self._drift_checking
            and (now - self._last_drift_check) >= 0.22
            and (now - self._anim_start) >= 0.65
        ):
            step0 = self._steps[0]
            if step0.target_name and step0.bbox is not None:
                self._last_drift_check = now
                self._drift_checking = True
                orig_bb = step0.bbox
                orig_cx, orig_cy = orig_bb.center
                hwnd_snap = self._target_hwnd
                name_snap = step0.target_name
                win_rect_snap = self._target_initial_rect
                gen_snap = self._step_gen

                def _check_drift() -> None:
                    try:
                        live_bb = relocate_element_in_window(
                            hwnd_snap,
                            name_snap,
                            None,
                            hard_timeout_s=0.28,
                            hint_bbox=orig_bb,
                        )
                        if gen_snap != self._step_gen:
                            return
                        if live_bb is None:
                            self._dismiss_requested.emit(gen_snap)
                            return
                        ncx, ncy = live_bb.center
                        if abs(ncx - orig_cx) > 16 or abs(ncy - orig_cy) > 16:
                            self._dismiss_requested.emit(gen_snap)
                            return
                        if win_rect_snap is not None:
                            _wl, wt_top, _wr, wb_bot = win_rect_snap
                            if live_bb.bottom < wt_top + 60 or live_bb.top > wb_bot - 15:
                                self._dismiss_requested.emit(gen_snap)
                    finally:
                        self._drift_checking = False

                threading.Thread(target=_check_drift, daemon=True).start()

        if not self._is_target_window_active():
            if self.isVisible():
                self.hide()
            return
        if not self.isVisible():
            self.show()
            _apply_win32_click_through(int(self.winId()))
        self.update()

    def _is_target_window_active(self) -> bool:
        """Show arrows ONLY when the taught window (or the glideX bar over it) is in the foreground."""
        if not IS_WINDOWS or not self._target_hwnd:
            return True
        try:
            u32 = ctypes.windll.user32
            if not u32.IsWindow(self._target_hwnd) or u32.IsIconic(self._target_hwnd):
                return False
            fg = int(u32.GetForegroundWindow() or 0)
            if fg == self._target_hwnd:
                return True
            if self._bar_hwnd and fg == self._bar_hwnd:
                return True
            return False
        except Exception:
            return True

    def _get_bar_local_rect(self) -> QRectF | None:
        """Return the Floating Bar's logical QRectF on this overlay so callout cards avoid overlapping it."""
        if not IS_WINDOWS or not self._bar_hwnd:
            return None
        _t, br = _get_window_title_and_rect(self._bar_hwnd)
        if br is None:
            return None
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))
        origin = self.geometry().topLeft()
        l, t, r, b = br
        if r <= l or b <= t:
            return None
        return QRectF(
            (l / dpr) - origin.x() - 8.0,
            (t / dpr) - origin.y() - 8.0,
            ((r - l) / dpr) + 16.0,
            ((b - t) / dpr) + 16.0,
        )

    def _choose_anchor_and_direction(
        self,
        local_rect: QRectF,
        card_w: float,
        card_h: float,
        arrow_len: float,
        avoid_rect: QRectF | None = None,
    ) -> tuple[QPointF, QPointF, QRectF, str]:
        """Pick the cleanest side (right, left, bottom, top) so curved arrow & card never clip
        screen edges AND never overlap the bottom-right Floating Bar."""
        w = float(self.width())
        h = float(self.height())
        # Respect Windows Taskbar boundary (availableGeometry) so bottom cards never clip under taskbar!
        app = QApplication.instance()
        if app is not None and app.primaryScreen() is not None:
            avail = app.primaryScreen().availableGeometry()
            origin_y = self.geometry().top()
            avail_h = float(avail.bottom() - origin_y)
            if avail_h >= 240.0:
                h = min(h, avail_h)
        margin = 16.0
        gap = 10.0

        # Giant whole-page container fallback (>75% width and >65% height): point to top-center
        if local_rect.width() > w * 0.75 and local_rect.height() > h * 0.65:
            tip = QPointF(local_rect.center().x(), max(margin, local_rect.top() + 18.0))
            tail = QPointF(tip.x() + 14.0, tip.y() + arrow_len)
            cx = max(margin, min(tail.x() - card_w / 2.0, w - card_w - margin))
            cy = max(margin, min(tail.y(), h - card_h - margin))
            return tip, tail, QRectF(cx, cy, card_w, card_h), "bottom"

        candidates: list[tuple[bool, QPointF, QPointF, QRectF, str]] = []

        def _make_right() -> tuple[bool, QPointF, QPointF, QRectF, str] | None:
            if local_rect.right() + gap + arrow_len + card_w + margin <= w:
                tip = QPointF(local_rect.right() + gap, local_rect.center().y())
                tail = QPointF(tip.x() + arrow_len, tip.y() - 10.0)
                cy = max(margin, min(tail.y() - card_h / 2.0, h - card_h - margin))
                return (True, tip, tail, QRectF(tail.x(), cy, card_w, card_h), "right")
            return None

        def _make_left() -> tuple[bool, QPointF, QPointF, QRectF, str] | None:
            if local_rect.left() - gap - arrow_len - card_w - margin >= 0:
                tip = QPointF(local_rect.left() - gap, local_rect.center().y())
                tail = QPointF(tip.x() - arrow_len, tip.y() - 10.0)
                cy = max(margin, min(tail.y() - card_h / 2.0, h - card_h - margin))
                return (True, tip, tail, QRectF(tail.x() - card_w, cy, card_w, card_h), "left")
            return None

        def _make_bottom() -> tuple[bool, QPointF, QPointF, QRectF, str] | None:
            if local_rect.bottom() + gap + arrow_len + card_h + margin <= h:
                tip = QPointF(local_rect.center().x(), local_rect.bottom() + gap)
                tail = QPointF(tip.x() + 14.0, tip.y() + arrow_len)
                cx = max(margin, min(tail.x() - card_w / 2.0, w - card_w - margin))
                return (True, tip, tail, QRectF(cx, tail.y(), card_w, card_h), "bottom")
            return None

        def _make_top() -> tuple[bool, QPointF, QPointF, QRectF, str]:
            fits_above = local_rect.top() - gap - arrow_len - card_h - margin >= 0
            tip_a = QPointF(
                local_rect.center().x(),
                max(margin + arrow_len + card_h, local_rect.top() - gap),
            )
            tail_a = QPointF(tip_a.x() + 14.0, tip_a.y() - arrow_len)
            cx_a = max(margin, min(tail_a.x() - card_w / 2.0, w - card_w - margin))
            cy_a = max(margin, tail_a.y() - card_h)
            return (fits_above, tip_a, tail_a, QRectF(cx_a, cy_a, card_w, card_h), "top")

        # Smart Ribbon/Toolbar & Status-Bar awareness:
        # - Top horizontal menu/ribbon buttons (Paint, Word, Excel, PowerPoint, Notepad, VLC):
        #   prefer "bottom" (arrow points UP from empty canvas below) so the rest of the toolbar stays 100% uncovered!
        # - Bottom status/playback bar buttons: prefer "top" (arrow points DOWN from above)!
        is_top_toolbar_item = local_rect.bottom() <= 175.0 and local_rect.height() <= 78.0
        is_bottom_bar_item = local_rect.top() >= (h - 145.0) and local_rect.height() <= 78.0

        if is_top_toolbar_item:
            order = (_make_bottom, _make_right, _make_left, _make_top)
        elif is_bottom_bar_item:
            order = (_make_top, _make_left, _make_right, _make_bottom)
        else:
            order = (_make_right, _make_left, _make_bottom, _make_top)

        for builder in order:
            cand = builder()
            if cand is not None:
                candidates.append(cand)

        # 5. Extended-reach Floating-Bar avoidance candidates (for bottom-right status-bar controls
        # like Excel/PowerPoint View & Zoom buttons sitting directly beneath the glideX Floating Bar!):
        if avoid_rect is not None:
            # 5a. Place callout card cleanly to the LEFT of the Floating Bar with a sweeping right arrow
            left_of_bar_x = avoid_rect.left() - 12.0 - card_w
            if left_of_bar_x >= margin and local_rect.left() - gap > avoid_rect.left() - 8.0:
                tip_lb = QPointF(local_rect.left() - gap, local_rect.center().y())
                cy_lb = max(margin, min(tip_lb.y() - card_h * 0.65, h - card_h - margin))
                cr_lb = QRectF(left_of_bar_x, cy_lb, card_w, card_h)
                tail_lb = QPointF(cr_lb.right(), min(cr_lb.bottom() - 16.0, max(cr_lb.top() + 18.0, tip_lb.y() - 12.0)))
                if not cr_lb.intersects(avoid_rect):
                    candidates.append((True, tip_lb, tail_lb, cr_lb, "left"))

            # 5b. Place callout card cleanly ABOVE the Floating Bar with a sweeping downward arrow
            above_bar_y = avoid_rect.top() - 14.0 - card_h
            if above_bar_y >= margin and local_rect.top() - gap > avoid_rect.top():
                tip_ab = QPointF(local_rect.center().x(), local_rect.top() - gap)
                cx_ab = max(margin, min(tip_ab.x() - card_w * 0.5, w - card_w - margin))
                cr_ab = QRectF(cx_ab, above_bar_y, card_w, card_h)
                tail_ab = QPointF(
                    min(cr_ab.right() - 24.0, max(cr_ab.left() + 24.0, tip_ab.x() + 14.0)),
                    cr_ab.bottom(),
                )
                if not cr_ab.intersects(avoid_rect):
                    candidates.append((True, tip_ab, tail_ab, cr_ab, "top"))

        # Prefer candidates that fit cleanly AND do not collide with the Floating Bar
        for fits, tip, tail, cr, side in candidates:
            if fits and (avoid_rect is None or not cr.intersects(avoid_rect)):
                return tip, tail, cr, side
        for fits, tip, tail, cr, side in candidates:
            if fits:
                return tip, tail, cr, side
        for _fits, tip, tail, cr, side in candidates:
            if avoid_rect is None or not cr.intersects(avoid_rect):
                return tip, tail, cr, side
        _f, tip, tail, cr, side = candidates[-1]
        return tip, tail, cr, side

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        # Explicitly wipe the Win32 WS_EX_LAYERED alpha buffer every frame (zero ghost pixels!)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), Qt.GlobalColor.transparent)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

        if not self._steps or not self._is_target_window_active():
            painter.end()
            return

        now = time.monotonic()
        elapsed = max(0.0, now - self._anim_start)
        # Smooth ease-out entrance (0 -> 1 over 260ms)
        t_in = min(1.0, elapsed / 0.26)
        ease_in = 1.0 - (1.0 - t_in) ** 3
        # Graceful fade-out multiplier
        fade_out = 1.0
        if self._fade_out_start is not None:
            fade_out = max(0.0, 1.0 - (now - self._fade_out_start) / 0.16)

        # Calm, refined 0.95 Hz breathing float (±3.5 px)
        bob = math.sin(elapsed * 2.0 * math.pi * 0.95) * 3.5
        ripple = (elapsed % 1.6) / 1.6

        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setOpacity(max(0.0, min(1.0, (0.12 + 0.88 * ease_in) * fade_out)))
        origin = self.geometry().topLeft()
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))

        for step in self._steps:
            if step.bbox is None:
                continue

            # Subtle tech-purple palette (crisp Linear / Raycast tech theme, readable on light & dark sites)
            lavender = QColor("#C084FC")
            purple = QColor("#9333EA")
            violet = QColor("#6D28D9")

            local_rect = QRectF(
                (step.bbox.left / dpr) - origin.x(),
                (step.bbox.top / dpr) - origin.y(),
                max(10.0, float(step.bbox.width) / dpr),
                max(10.0, float(step.bbox.height) / dpr),
            )
            local_rect = local_rect.intersected(QRectF(4.0, 4.0, self.width() - 8.0, self.height() - 8.0))
            if local_rect.isEmpty():
                continue

            # 1. Subtle tech-purple focus halo around buttons/inputs (skip giant container boxes >280x90)
            if local_rect.width() <= 280.0 and local_rect.height() <= 90.0:
                halo_rect = local_rect.adjusted(-3.0, -3.0, 3.0, 3.0)
                outer_halo = QColor(purple)
                outer_halo.setAlpha(55)
                painter.setBrush(Qt.BrushStyle.NoBrush)
                painter.setPen(QPen(outer_halo, 5.5))
                painter.drawRoundedRect(halo_rect, 8.0, 8.0)

                ring_grad = QLinearGradient(halo_rect.topLeft(), halo_rect.bottomRight())
                ring_grad.setColorAt(0.0, lavender)
                ring_grad.setColorAt(0.55, purple)
                ring_grad.setColorAt(1.0, violet)
                painter.setPen(QPen(QBrush(ring_grad), 1.8))
                painter.drawRoundedRect(halo_rect, 8.0, 8.0)

            # Measure typography generously with exact float point sizes so body text NEVER clips at 125%/150% DPI
            title_text = (step.title or f"Step {step.step_number}").strip()
            body_text = (step.instruction or "").strip()
            title_font = QFont("Segoe UI")
            title_font.setPointSizeF(9.5)
            title_font.setWeight(QFont.Weight.DemiBold)
            body_font = QFont("Segoe UI")
            body_font.setPointSizeF(8.8)
            hint_font = QFont("Segoe UI")
            hint_font.setPointSizeF(7.2)
            fm_t = QFontMetrics(title_font)
            fm_b = QFontMetrics(body_font)

            max_text_w = 324.0
            t_w = min(max_text_w, float(fm_t.horizontalAdvance(title_text)) + 6.0)
            b_w = min(max_text_w, float(fm_b.horizontalAdvance(body_text)) + 6.0) if body_text else 0.0
            content_w = max(192.0, t_w, b_w)
            card_w = content_w + 58.0
            draw_tw = int(card_w - 56.0)

            if body_text:
                body_rect_calc = fm_b.boundingRect(
                    QRect(0, 0, max(120, draw_tw - 4), 1000),
                    Qt.TextFlag.TextWordWrap,
                    body_text,
                )
                body_h = min(240.0, float(body_rect_calc.height()) + 14.0)
            else:
                body_h = 0.0
            card_h = max(60.0, 35.0 + body_h + 25.0)
            arrow_len = 52.0

            bar_avoid = self._get_bar_local_rect()
            base_tip, base_tail, card_rect, side = self._choose_anchor_and_direction(
                local_rect, card_w, card_h, arrow_len, avoid_rect=bar_avoid
            )

            dx = base_tip.x() - base_tail.x()
            dy = base_tip.y() - base_tail.y()
            dist = max(1.0, math.hypot(dx, dy))
            ux, uy = dx / dist, dy / dist

            slide_offset = (1.0 - ease_in) * 16.0
            shift = bob - slide_offset
            tip = QPointF(base_tip.x() + ux * shift, base_tip.y() + uy * shift)
            tail = QPointF(base_tail.x() + ux * (shift * 0.45), base_tail.y() + uy * (shift * 0.45))

            # 2. Tech-purple sonar ripple right at the exact target anchor point
            anchor = QPointF(base_tip.x() + ux * 3.0, base_tip.y() + uy * 3.0)
            ripple_r = 6.0 + ripple * 16.0
            ripple_col = QColor(purple)
            ripple_col.setAlpha(max(0, int((1.0 - ripple) * 175)))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ripple_col, 2.0))
            painter.drawEllipse(anchor, ripple_r, ripple_r)

            dot_grad = QRadialGradient(anchor, 9.5)
            c0 = QColor(lavender)
            c0.setAlpha(245)
            c1 = QColor(purple)
            c1.setAlpha(0)
            dot_grad.setColorAt(0.0, c0)
            dot_grad.setColorAt(1.0, c1)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(dot_grad))
            painter.drawEllipse(anchor, 9.5, 9.5)

            # 3. Sculpted curved cubic-Bezier pointer arrow (violet -> purple -> lavender)
            mid_x = (tail.x() + tip.x()) * 0.5
            mid_y = (tail.y() + tip.y()) * 0.5
            curve_lift = -10.0 if side in ("left", "right") else 0.0
            curve_side = 10.0 if side in ("top", "bottom") else 0.0
            ctrl1 = QPointF(mid_x + curve_side * 0.6, tail.y() + curve_lift * 0.35)
            ctrl2 = QPointF(mid_x - curve_side * 0.2, tip.y() + curve_lift * 0.15)

            tdx = tip.x() - ctrl2.x()
            tdy = tip.y() - ctrl2.y()
            tdist = max(1.0, math.hypot(tdx, tdy))
            tux, tuy = tdx / tdist, tdy / tdist
            tpx, tpy = -tuy, tux

            head_len = 15.5
            head_half_w = 7.4
            shaft_end = QPointF(tip.x() - tux * (head_len * 0.78), tip.y() - tuy * (head_len * 0.78))

            shaft_path = QPainterPath(tail)
            shaft_path.cubicTo(ctrl1, ctrl2, shaft_end)

            arrow_head = QPolygonF(
                [
                    tip,
                    QPointF(tip.x() - tux * head_len + tpx * head_half_w, tip.y() - tuy * head_len + tpy * head_half_w),
                    QPointF(tip.x() - tux * (head_len * 0.68), tip.y() - tuy * (head_len * 0.68)),
                    QPointF(tip.x() - tux * head_len - tpx * head_half_w, tip.y() - tuy * head_len - tpy * head_half_w),
                ]
            )

            # Crisp dark drop-shadow + subtle purple aura around arrow for contrast on light & dark pages
            painter.save()
            painter.translate(0.0, 2.5)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(12, 8, 26, 130), 5.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawPath(shaft_path)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor(12, 8, 26, 130)))
            painter.drawPolygon(arrow_head)
            painter.restore()

            arrow_grad = QLinearGradient(tail, tip)
            arrow_grad.setColorAt(0.0, violet)
            arrow_grad.setColorAt(0.55, purple)
            arrow_grad.setColorAt(1.0, lavender)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QBrush(arrow_grad), 3.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawPath(shaft_path)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(arrow_grad))
            painter.drawPolygon(arrow_head)

            # 4. Sleek dark obsidian-violet tech callout card with subtle purple rim glow
            card_shifted = card_rect.translated(ux * (-slide_offset * 0.4), uy * (-slide_offset * 0.4))

            for spread, dy_sh, alpha in ((10.0, 4.0, 22), (5.0, 2.5, 40), (2.0, 1.2, 58)):
                r_sh = 13.0 + spread * 0.5
                sh_path = QPainterPath()
                sh_path.addRoundedRect(
                    card_shifted.adjusted(-spread * 0.5, dy_sh - spread * 0.15, spread * 0.5, dy_sh + spread * 0.5),
                    r_sh,
                    r_sh,
                )
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(QColor(8, 5, 18, alpha)))
                painter.drawPath(sh_path)

            card_path = QPainterPath()
            card_path.addRoundedRect(card_shifted, 13.0, 13.0)
            card_bg = QLinearGradient(card_shifted.topLeft(), card_shifted.bottomRight())
            card_bg.setColorAt(0.0, QColor(20, 16, 32, 248))
            card_bg.setColorAt(1.0, QColor(12, 10, 20, 248))
            painter.setBrush(QBrush(card_bg))

            border_grad = QLinearGradient(card_shifted.topLeft(), card_shifted.bottomRight())
            b0 = QColor(lavender)
            b0.setAlpha(185)
            b1 = QColor(violet)
            b1.setAlpha(165)
            border_grad.setColorAt(0.0, b0)
            border_grad.setColorAt(1.0, b1)
            painter.setPen(QPen(QBrush(border_grad), 1.35))
            painter.drawPath(card_path)

            # Subtle top-edge purple-glass specular sheen
            painter.setPen(QPen(QColor(192, 132, 252, 48), 1.0))
            painter.drawLine(
                QPointF(card_shifted.left() + 14.0, card_shifted.top() + 1.2),
                QPointF(card_shifted.right() - 14.0, card_shifted.top() + 1.2),
            )

            # Tech-purple gradient step-number badge
            badge_d = 25.0
            badge_rect = QRectF(
                card_shifted.left() + 12.0,
                card_shifted.top() + 12.0,
                badge_d,
                badge_d,
            )
            badge_grad = QLinearGradient(badge_rect.topLeft(), badge_rect.bottomRight())
            badge_grad.setColorAt(0.0, lavender)
            badge_grad.setColorAt(1.0, violet)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(badge_grad))
            painter.drawEllipse(badge_rect)

            badge_font = QFont("Segoe UI", 9, QFont.Weight.Bold)
            painter.setFont(badge_font)
            painter.setPen(QColor("#FFFFFF"))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, str(step.step_number))

            # Crisp title + full-fit wrapped body + dedicated bottom dismiss hint
            tx = card_shifted.left() + 45.0
            tw = card_shifted.width() - 56.0
            painter.setFont(title_font)
            painter.setPen(QColor("#F8FAFC"))
            painter.drawText(
                QRectF(tx, card_shifted.top() + 10.0, tw, 20.0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                fm_t.elidedText(title_text, Qt.TextElideMode.ElideRight, int(tw)),
            )
            if body_text:
                painter.setFont(body_font)
                painter.setPen(QColor("#E2E8F0"))
                painter.drawText(
                    QRectF(tx, card_shifted.top() + 33.0, tw, body_h),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
                    body_text,
                )

            painter.setFont(hint_font)
            painter.setPen(QColor("#94A3B8"))
            painter.drawText(
                QRectF(tx, card_shifted.bottom() - 17.0, tw, 13.0),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                "Scroll or click to dismiss",
            )

        painter.end()
