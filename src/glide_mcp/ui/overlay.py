"""Click-through transparent PySide6 Teaching Mode Animated Pointer Overlay.

Renders a refined, 60 FPS animated vector arrow + soft pulsing radial beacon + frosted
glassmorphic callout card pointing directly at the active Teach Mode button/control —
zero cluttered highlight boxes, 100% OS-level click-through so the user can click right
through the overlay onto the real app.
"""

from __future__ import annotations

import ctypes
import math
import sys
import time

from PySide6.QtCore import QPointF, QRect, QRectF, Qt, QTimer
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

IS_WINDOWS = sys.platform == "win32"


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


class TeachOverlayWindow(QWidget):
    """Full-desktop click-through transparent overlay with smooth 60 FPS animated pointer arrows."""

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
        self._target_hwnd: int = 0
        self._bar_hwnd: int = 0
        self._anim_start: float = time.monotonic()
        self._timer = QTimer(self)
        self._timer.setInterval(16)  # ~60 FPS smooth pointer animation
        self._timer.timeout.connect(self._on_tick)
        self._sync_virtual_geometry()

    def _on_tick(self) -> None:
        if not self._steps:
            self._timer.stop()
            self.hide()
            return
        if not self._is_target_window_active():
            if self.isVisible():
                self.hide()
            return
        if not self.isVisible():
            self.show()
            _apply_win32_click_through(int(self.winId()))
        self.update()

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
        self._steps = valid
        self._target_hwnd = int(target_hwnd or 0)
        self._bar_hwnd = int(bar_hwnd or 0)
        if self._steps:
            self._anim_start = time.monotonic()
            self._sync_virtual_geometry()
            self.show()
            _apply_win32_click_through(int(self.winId()))
            if not self._timer.isActive():
                self._timer.start()
            self.update()
        else:
            self.clear_steps()

    def clear_steps(self) -> None:
        self._steps = []
        self._target_hwnd = 0
        if self._timer.isActive():
            self._timer.stop()
        self.hide()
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
            # Keep visible while user clicks Next/Prev on the glideX bar, as long as target window
            # is still directly behind it (not covered by another full app)
            if self._bar_hwnd and fg == self._bar_hwnd:
                return True
            return False
        except Exception:
            return True

    def _choose_anchor_and_direction(
        self,
        local_rect: QRectF,
        card_w: float,
        card_h: float,
        arrow_len: float,
    ) -> tuple[QPointF, QPointF, QRectF]:
        """Pick the cleanest side (right, left, bottom, top) so arrow & callout never clip."""
        w = float(self.width())
        h = float(self.height())
        margin = 16.0
        gap = 8.0

        # Candidate 1: Arrow approaches from the RIGHT pointing LEFT at button's right edge
        if local_rect.right() + gap + arrow_len + card_w + margin <= w:
            tip = QPointF(local_rect.right() + gap, local_rect.center().y())
            tail = QPointF(tip.x() + arrow_len, tip.y())
            cy = max(margin, min(tail.y() - card_h / 2.0, h - card_h - margin))
            return tip, tail, QRectF(tail.x(), cy, card_w, card_h)

        # Candidate 2: Arrow approaches from the LEFT pointing RIGHT at button's left edge
        if local_rect.left() - gap - arrow_len - card_w - margin >= 0:
            tip = QPointF(local_rect.left() - gap, local_rect.center().y())
            tail = QPointF(tip.x() - arrow_len, tip.y())
            cy = max(margin, min(tail.y() - card_h / 2.0, h - card_h - margin))
            return tip, tail, QRectF(tail.x() - card_w, cy, card_w, card_h)

        # Candidate 3: Arrow approaches from BELOW pointing UP at button's bottom edge
        if local_rect.bottom() + gap + arrow_len + card_h + margin <= h:
            tip = QPointF(local_rect.center().x(), local_rect.bottom() + gap)
            tail = QPointF(tip.x(), tip.y() + arrow_len)
            cx = max(margin, min(tail.x() - card_w / 2.0, w - card_w - margin))
            return tip, tail, QRectF(cx, tail.y(), card_w, card_h)

        # Candidate 4: Arrow approaches from ABOVE pointing DOWN at button's top edge
        tip = QPointF(local_rect.center().x(), max(margin + arrow_len + card_h, local_rect.top() - gap))
        tail = QPointF(tip.x(), tip.y() - arrow_len)
        cx = max(margin, min(tail.x() - card_w / 2.0, w - card_w - margin))
        cy = max(margin, tail.y() - card_h)
        return tip, tail, QRectF(cx, cy, card_w, card_h)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        # Explicitly wipe the Win32 WS_EX_LAYERED alpha buffer every frame so previous
        # arrows/rings can NEVER leave frozen ghost pixels behind!
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), Qt.GlobalColor.transparent)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)

        if not self._steps or not self._is_target_window_active():
            painter.end()
            return

        elapsed = max(0.0, time.monotonic() - self._anim_start)
        # Smooth cubic ease-out entrance (0 -> 1 over 240ms)
        t_in = min(1.0, elapsed / 0.24)
        ease_in = 1.0 - (1.0 - t_in) ** 3
        # Gentle 1.25 Hz sinusoidal bobbing along the arrow axis (±5 px)
        bob = math.sin(elapsed * 2.0 * math.pi * 1.25) * 5.0
        # Smooth pulsing radial ripple (0 -> 1 every 1.4s)
        ripple = (elapsed % 1.4) / 1.4

        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing, True)
        painter.setOpacity(0.15 + 0.85 * ease_in)
        origin = self.geometry().topLeft()
        # Convert Win32 physical pixel coordinates (e.g. 1920x1200) -> Qt logical DIPs (e.g. 1536x960 at 125% DPI)
        dpr = max(1.0, float(self.devicePixelRatioF() or 1.0))

        for step in self._steps:
            if step.bbox is None:
                continue

            accent = QColor(step.accent_color or "#38BDF8")
            accent_bright = QColor("#7DD3FC")
            accent_deep = QColor("#0284C7")

            local_rect = QRectF(
                (step.bbox.left / dpr) - origin.x(),
                (step.bbox.top / dpr) - origin.y(),
                max(10.0, float(step.bbox.width) / dpr),
                max(10.0, float(step.bbox.height) / dpr),
            )
            # Clamp into visible screen bounds in case a control sits partially off-edge
            local_rect = local_rect.intersected(QRectF(4.0, 4.0, self.width() - 8.0, self.height() - 8.0))
            if local_rect.isEmpty():
                continue

            # Subtle hairline ring around the exact target button (clean, zero clutter)
            ring_col = QColor(accent)
            ring_col.setAlpha(135)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ring_col, 1.5))
            painter.drawRoundedRect(local_rect.adjusted(-2.0, -2.0, 2.0, 2.0), 7.0, 7.0)

            # Measure callout card typography cleanly
            title_text = (step.title or f"Step {step.step_number}").strip()
            body_text = (step.instruction or "").strip()
            title_font = QFont("Segoe UI", 9, QFont.Weight.DemiBold)
            body_font = QFont("Segoe UI", 8.5)
            fm_t = QFontMetrics(title_font)
            fm_b = QFontMetrics(body_font)

            max_text_w = 270.0
            t_w = min(max_text_w, float(fm_t.horizontalAdvance(title_text)))
            b_w = min(max_text_w, float(fm_b.horizontalAdvance(body_text))) if body_text else 0.0
            content_w = max(140.0, t_w, b_w)
            card_w = content_w + 54.0  # badge + padding

            body_rect_calc = fm_b.boundingRect(
                QRect(0, 0, int(content_w), 200),
                Qt.TextFlag.TextWordWrap,
                body_text,
            )
            body_h = min(68.0, float(body_rect_calc.height())) if body_text else 0.0
            card_h = max(44.0, 22.0 + body_h + (16.0 if body_text else 12.0))
            arrow_len = 46.0

            base_tip, base_tail, card_rect = self._choose_anchor_and_direction(
                local_rect, card_w, card_h, arrow_len
            )

            # Direction unit vector from tail -> tip
            dx = base_tip.x() - base_tail.x()
            dy = base_tip.y() - base_tail.y()
            dist = max(1.0, math.hypot(dx, dy))
            ux, uy = dx / dist, dy / dist
            px, py = -uy, ux  # perpendicular

            # Entrance slide-in + sinusoidal bob along arrow axis
            slide_offset = (1.0 - ease_in) * 18.0
            shift = bob - slide_offset
            tip = QPointF(base_tip.x() + ux * shift, base_tip.y() + uy * shift)
            tail = QPointF(base_tail.x() + ux * (shift * 0.55), base_tail.y() + uy * (shift * 0.55))

            # 1. Subtle luminous radial beacon right at the target point (zero clutter!)
            beacon_center = QPointF(base_tip.x() + ux * 4.0, base_tip.y() + uy * 4.0)
            ripple_r = 7.0 + ripple * 16.0
            ripple_alpha = int((1.0 - ripple) * 140)
            ripple_col = QColor(accent)
            ripple_col.setAlpha(max(0, ripple_alpha))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(ripple_col, 2.0))
            painter.drawEllipse(beacon_center, ripple_r, ripple_r)

            glow_grad = QRadialGradient(beacon_center, 11.0)
            c_in = QColor(accent_bright)
            c_in.setAlpha(220)
            c_out = QColor(accent)
            c_out.setAlpha(0)
            glow_grad.setColorAt(0.0, c_in)
            glow_grad.setColorAt(1.0, c_out)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(glow_grad))
            painter.drawEllipse(beacon_center, 11.0, 11.0)

            # 2. Sleek tapered vector arrow with soft drop shadow & metallic sky-blue gradient
            head_len = 15.0
            head_half_w = 7.5
            shaft_base_end = QPointF(tip.x() - ux * (head_len - 2.0), tip.y() - uy * (head_len - 2.0))

            arrow_head = QPolygonF(
                [
                    tip,
                    QPointF(tip.x() - ux * head_len + px * head_half_w, tip.y() - uy * head_len + py * head_half_w),
                    QPointF(tip.x() - ux * (head_len * 0.72), tip.y() - uy * (head_len * 0.72)),
                    QPointF(tip.x() - ux * head_len - px * head_half_w, tip.y() - uy * head_len - py * head_half_w),
                ]
            )

            # Soft shadow under shaft & arrowhead
            shadow_col = QColor(0, 0, 0, 115)
            painter.save()
            painter.translate(0.0, 2.5)
            painter.setPen(QPen(shadow_col, 5.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(tail, shaft_base_end)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(shadow_col))
            painter.drawPolygon(arrow_head)
            painter.restore()

            # Main gradient shaft & arrowhead
            grad = QLinearGradient(tail, tip)
            grad.setColorAt(0.0, accent_deep)
            grad.setColorAt(0.55, accent)
            grad.setColorAt(1.0, accent_bright)
            painter.setPen(QPen(QBrush(grad), 3.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(tail, shaft_base_end)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(grad))
            painter.drawPolygon(arrow_head)

            # 3. Refined dark frosted glassmorphic callout card at arrow tail
            card_shifted = card_rect.translated(ux * (-slide_offset * 0.5), uy * (-slide_offset * 0.5))

            # Subtle ambient shadow
            for spread, alpha in ((6.0, 26), (3.0, 50)):
                sh_path = QPainterPath()
                sh_path.addRoundedRect(card_shifted.adjusted(-spread / 2, 2.0, spread / 2, spread), 13, 13)
                painter.setPen(Qt.PenStyle.NoPen)
                painter.setBrush(QBrush(QColor(0, 0, 0, alpha)))
                painter.drawPath(sh_path)

            card_path = QPainterPath()
            card_path.addRoundedRect(card_shifted, 12, 12)
            painter.setBrush(QBrush(QColor(18, 19, 24, 244)))
            border_col = QColor(accent)
            border_col.setAlpha(155)
            painter.setPen(QPen(border_col, 1.15))
            painter.drawPath(card_path)

            # Glowing step-number pill badge inside left side of card
            badge_d = 24.0
            badge_rect = QRectF(
                card_shifted.left() + 12.0,
                card_shifted.top() + (card_shifted.height() - badge_d) / 2.0,
                badge_d,
                badge_d,
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(accent))
            painter.drawEllipse(badge_rect)

            badge_font = QFont("Segoe UI", 9, QFont.Weight.Bold)
            painter.setFont(badge_font)
            painter.setPen(QColor("#090D14"))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, str(step.step_number))

            # Title + concise "what it does" instruction
            tx = card_shifted.left() + 44.0
            tw = card_shifted.width() - 56.0
            painter.setFont(title_font)
            painter.setPen(QColor("#F8FAFC"))
            if body_text:
                painter.drawText(
                    QRectF(tx, card_shifted.top() + 8.0, tw, 18.0),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    fm_t.elidedText(title_text, Qt.TextElideMode.ElideRight, int(tw)),
                )
                painter.setFont(body_font)
                painter.setPen(QColor("#CBD5E1"))
                painter.drawText(
                    QRectF(tx, card_shifted.top() + 27.0, tw, card_shifted.height() - 33.0),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop | Qt.TextFlag.TextWordWrap,
                    body_text,
                )
            else:
                painter.drawText(
                    QRectF(tx, card_shifted.top(), tw, card_shifted.height()),
                    Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                    fm_t.elidedText(title_text, Qt.TextElideMode.ElideRight, int(tw)),
                )

        painter.end()
