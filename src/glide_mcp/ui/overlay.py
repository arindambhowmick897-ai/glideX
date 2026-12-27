"""Click-through transparent PySide6 Teaching Mode overlay.

Draws crisp rounded highlight boxes, step number badges, and instructional callouts
directly over elements in the approved window while allowing mouse clicks to pass
straight through to the real underlying application.
"""

from __future__ import annotations

import ctypes
import sys

from PySide6.QtCore import QRect, QRectF, Qt
from PySide6.QtGui import QBrush, QColor, QFont, QFontMetrics, QPainter, QPainterPath, QPen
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
        style = user32.GetWindowLongW(hwnd, gwl_exstyle)
        user32.SetWindowLongW(
            hwnd,
            gwl_exstyle,
            style | ws_ex_layered | ws_ex_transparent | ws_ex_toolwindow,
        )
    except Exception:
        pass


class TeachOverlayWindow(QWidget):
    """Full-desktop click-through transparent overlay for Teach Mode annotations."""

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
        self._sync_virtual_geometry()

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

    def set_steps(self, steps: list[TeachStep]) -> None:
        self._steps = list(steps)
        if self._steps:
            self._sync_virtual_geometry()
            self.show()
            _apply_win32_click_through(int(self.winId()))
            self.update()
        else:
            self.clear_steps()

    def clear_steps(self) -> None:
        self._steps = []
        self.update()
        self.hide()

    def paintEvent(self, _event) -> None:  # noqa: N802
        if not self._steps:
            return

        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        origin = self.geometry().topLeft()

        for step in self._steps:
            if step.bbox is None:
                continue

            accent = QColor(step.accent_color or "#38BDF8")
            fill = QColor(accent)
            fill.setAlpha(36)

            local_rect = QRectF(
                step.bbox.left - origin.x() - 3,
                step.bbox.top - origin.y() - 3,
                step.bbox.width + 6,
                step.bbox.height + 6,
            )

            # Soft outer glow
            glow = QColor(accent)
            glow.setAlpha(65)
            painter.setPen(QPen(glow, 6.0))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRoundedRect(local_rect.adjusted(-1, -1, 1, 1), 10, 10)

            # Crisp highlight border + subtle fill
            painter.setPen(QPen(accent, 2.2))
            painter.setBrush(QBrush(fill))
            painter.drawRoundedRect(local_rect, 9, 9)

            # Numbered step badge at top-left corner
            badge_size = 24.0
            badge_rect = QRectF(
                local_rect.left() - 10,
                local_rect.top() - 10,
                badge_size,
                badge_size,
            )
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(accent))
            painter.drawEllipse(badge_rect)

            badge_font = QFont("Segoe UI", 10, QFont.Weight.Bold)
            painter.setFont(badge_font)
            painter.setPen(QColor("#0B0D12"))
            painter.drawText(badge_rect, Qt.AlignmentFlag.AlignCenter, str(step.step_number))

            # Dark pill tooltip callout below (or above if near bottom edge)
            label_text = (
                f"{step.title}: {step.instruction}"
                if step.title
                else step.instruction
            ).strip()
            if label_text:
                tip_font = QFont("Segoe UI", 9, QFont.Weight.Medium)
                painter.setFont(tip_font)
                fm = QFontMetrics(tip_font)
                text_w = min(340, fm.horizontalAdvance(label_text) + 24)
                text_h = 32 if fm.horizontalAdvance(label_text) <= 316 else 48

                tip_x = max(12.0, min(local_rect.left(), self.width() - text_w - 12.0))
                tip_y = local_rect.bottom() + 8.0
                if tip_y + text_h > self.height() - 16:
                    tip_y = max(12.0, local_rect.top() - text_h - 10.0)

                tip_rect = QRectF(tip_x, tip_y, text_w, text_h)
                path = QPainterPath()
                path.addRoundedRect(tip_rect, 10, 10)

                painter.setPen(QPen(QColor("#3E3E44"), 1.0))
                painter.setBrush(QBrush(QColor(28, 28, 32, 238)))
                painter.drawPath(path)

                painter.setPen(QColor("#F4F4F6"))
                painter.drawText(
                    tip_rect.adjusted(10, 4, -10, -4),
                    Qt.AlignmentFlag.AlignVCenter | Qt.TextFlag.TextWordWrap,
                    label_text,
                )

        painter.end()
