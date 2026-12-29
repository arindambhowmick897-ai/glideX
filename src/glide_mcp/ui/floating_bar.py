"""Compact circular floating pop-up orb & expandable chat pill for Glide MCP.

UX design:
- Sits cleanly at bottom-center of the screen as a sleek 48x48 circular orb (freely draggable).
- Click the circular orb -> expands into a compact dark pill chat box (448x46) with:
  - Left '+' optional quick window-focus menu
  - Clickable ACT / TEACH mode badge
  - Text input box + circular Send (↑) button (no voice icons)
  - Top-right '×' close badge
- As soon as you send a command (or the MCP agent starts executing a task), it
  automatically collapses back into the small circular orb so it never blocks your screen!
- Right-click the orb for quick menu (Expand / Switch Mode / Stop).
"""

from __future__ import annotations

import argparse
import ctypes
import sys
import threading
from typing import Any

from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import (
    QBrush,
    QColor,
    QCursor,
    QFont,
    QFontMetrics,
    QLinearGradient,
    QPainter,
    QPainterPath,
    QPen,
)
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from glide_mcp.bootstrap import ensure_ollama_ready
from glide_mcp.config import GlideConfig
from glide_mcp.executor.batch import BatchExecutor
from glide_mcp.executor.direct_agent import DirectOnScreenAgent
from glide_mcp.ipc import LocalIPCClient
from glide_mcp.memory.local_llm import DeterministicBackend, LocalLLMBackend, OllamaBackend
from glide_mcp.models import SessionMode, TeachStep, UISnapshot, WindowInfo
from glide_mcp.perception.hittest import scroll_element_into_view_and_locate
from glide_mcp.perception.uia import extract_uia_snapshot
from glide_mcp.perception.windows import get_foreground_window, list_visible_windows
from glide_mcp.security import SecurityPolicyEngine
from glide_mcp.ui.overlay import TeachOverlayWindow


class _CircularOrbButton(QWidget):
    """Compact 38x38 dark circular floating orb with drag-vs-click detection and pulse ring."""

    clicked = Signal()
    context_menu_requested = Signal(QPoint)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(38, 38)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._mode = SessionMode.ACT
        self._executing = False
        self._hovered = False
        self._pulse_phase = 0
        self._press_global: QPoint | None = None
        self._dragged = False
        self.setToolTip("glideX — Click to open command box, drag to move, right-click for menu")

        self._pulse_timer = QTimer(self)
        self._pulse_timer.setInterval(90)
        self._pulse_timer.timeout.connect(self._tick_pulse)

    def set_state(self, mode: SessionMode, executing: bool) -> None:
        self._mode = mode
        self._executing = executing
        if executing:
            if not self._pulse_timer.isActive():
                self._pulse_timer.start()
        else:
            self._pulse_timer.stop()
            self._pulse_phase = 0
        self.update()

    def _tick_pulse(self) -> None:
        self._pulse_phase = (self._pulse_phase + 1) % 20
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.RightButton:
            self.context_menu_requested.emit(event.globalPosition().toPoint())
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self._press_global = event.globalPosition().toPoint()
            self._dragged = False
            parent = self.window()
            if hasattr(parent, "_begin_drag"):
                parent._begin_drag(self._press_global)
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._press_global is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            cur = event.globalPosition().toPoint()
            if (cur - self._press_global).manhattanLength() > 5:
                self._dragged = True
            parent = self.window()
            if self._dragged and hasattr(parent, "_continue_drag"):
                parent._continue_drag(cur)
            event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            parent = self.window()
            if hasattr(parent, "_end_drag"):
                parent._end_drag()
            if not self._dragged:
                self.clicked.emit()
            self._press_global = None
            self._dragged = False
            event.accept()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        # Subtle ambient dark-violet halo (painted directly — zero QGraphicsEffect offscreen cache!)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(12, 8, 24, 95))
        painter.drawEllipse(QRectF(1.0, 2.0, self.width() - 2.0, self.height() - 2.0))

        # Obsidian tech-purple orb with subtle purple pulse ring
        if self._executing:
            accent = QColor("#A855F7")
            wave = abs(10 - self._pulse_phase) / 10.0
            ring_alpha = int(155 + wave * 100)
            ring_w = 2.4
        elif self._mode == SessionMode.TEACH:
            accent = QColor("#A855F7")
            ring_alpha = 235 if self._hovered else 185
            ring_w = 1.8
        else:
            accent = QColor("#C084FC" if self._hovered else "#8B5CF6")
            ring_alpha = 230 if self._hovered else 175
            ring_w = 1.8

        bg = QColor("#211B38" if self._hovered else "#151125")
        ring = QColor(accent)
        ring.setAlpha(ring_alpha)

        painter.setPen(QPen(ring, ring_w))
        painter.setBrush(bg)
        painter.drawEllipse(QRectF(3.0, 3.0, self.width() - 6.0, self.height() - 6.0))

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        if self._executing:
            painter.setPen(Qt.PenStyle.NoPen)
            for idx, offset in enumerate((-6.0, 0.0, 6.0)):
                active_dot = (self._pulse_phase // 3) % 3 == idx
                c = QColor("#C084FC" if active_dot else "#4C3B78")
                r = 2.4 if active_dot else 1.7
                painter.setBrush(c)
                painter.drawEllipse(QPointF(cx + offset, cy), r, r)
        else:
            pen = QPen(QColor("#F3E8FF" if self._hovered else "#E2E8F0"), 1.8)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
            painter.setPen(pen)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            path = QPainterPath()
            path.moveTo(QPointF(cx - 4.5, cy + 1.8))
            path.lineTo(QPointF(cx, cy - 2.8))
            path.lineTo(QPointF(cx + 4.5, cy + 1.8))
            painter.drawPath(path)

        painter.end()


class _TechSurfaceFrame(QFrame):
    """Direct-painted obsidian tech-purple card/pill frame.

    Avoids Qt's `QGraphicsDropShadowEffect` offscreen pixmap cache on Windows
    `WS_EX_LAYERED` windows, completely eliminating stale button ghosting on resize!
    """

    def __init__(self, radius: float = 14.0, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._radius = radius
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        rect = QRectF(self.rect()).adjusted(1.5, 1.5, -1.5, -2.5)
        r = self._radius

        # Crisp 2-layer subtle dark-violet drop shadow inside widget bounds
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(8, 5, 18, 85))
        painter.drawRoundedRect(rect.adjusted(-1.0, 1.5, 1.0, 2.2), r + 1.0, r + 1.0)

        # Deep obsidian-violet tech gradient surface
        bg_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        bg_grad.setColorAt(0.0, QColor(22, 18, 36, 248))
        bg_grad.setColorAt(1.0, QColor(14, 11, 24, 248))
        painter.setBrush(QBrush(bg_grad))

        # Subtle purple rim gradient (matches TeachOverlayWindow callout card)
        rim_grad = QLinearGradient(rect.topLeft(), rect.bottomRight())
        rim_grad.setColorAt(0.0, QColor(192, 132, 252, 175))
        rim_grad.setColorAt(1.0, QColor(109, 40, 217, 160))
        painter.setPen(QPen(QBrush(rim_grad), 1.25))
        painter.drawRoundedRect(rect, r, r)

        # Subtle top specular glass line
        if rect.width() > 36:
            painter.setPen(QPen(QColor(192, 132, 252, 42), 1.0))
            painter.drawLine(
                QPointF(rect.left() + r, rect.top() + 1.1),
                QPointF(rect.right() - r, rect.top() + 1.1),
            )
        painter.end()


class _SendActionButton(QPushButton):
    """Clean circular right-side Send button with a crisp upward arrow icon."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setFixedSize(34, 34)
        self.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self._mode = SessionMode.ACT
        self._hovered = False
        self.setToolTip("Send command (Enter)")

    def set_mode(self, mode: SessionMode) -> None:
        self._mode = mode
        self.update()

    def enterEvent(self, event) -> None:  # noqa: N802
        self._hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event) -> None:  # noqa: N802
        self._hovered = False
        self.update()
        super().leaveEvent(event)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        bg = QColor("#3B276B" if self._hovered else "#271D45")
        ring = QColor("#C084FC" if self._hovered else "#9333EA")
        ring.setAlpha(230 if self._hovered else 175)

        painter.setPen(QPen(ring, 1.4))
        painter.setBrush(bg)
        painter.drawEllipse(QRectF(2, 2, self.width() - 4, self.height() - 4))

        arrow_color = QColor("#FAF5FF" if self._hovered else "#E9D5FF")
        pen = QPen(arrow_color, 2.0)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)

        cx = self.width() / 2.0
        cy = self.height() / 2.0
        path = QPainterPath()
        path.moveTo(QPointF(cx, cy + 5.5))
        path.lineTo(QPointF(cx, cy - 5.0))
        path.moveTo(QPointF(cx - 4.2, cy - 0.8))
        path.lineTo(QPointF(cx, cy - 5.0))
        path.lineTo(QPointF(cx + 4.2, cy - 0.8))
        painter.drawPath(path)

        painter.end()


class GlideFloatingBar(QWidget):
    """Bottom-center circular pop-up orb that expands into a compact chat pill and
    automatically collapses back into a circle while executing a task."""

    ipc_message_received = Signal(dict)
    local_reply_ready = Signal(str)
    teach_arrow_ready = Signal(int, object)

    def __init__(
        self,
        ipc_client: LocalIPCClient | None = None,
        initial_mode: SessionMode = SessionMode.ACT,
        policy: SecurityPolicyEngine | None = None,
        config: GlideConfig | None = None,
        start_collapsed: bool = True,
    ) -> None:
        super().__init__(None)
        self.config = config or GlideConfig()
        self.ipc_client = ipc_client
        self.policy = policy or SecurityPolicyEngine(self.config)
        self.mode = initial_mode
        self._user_set_mode: bool = False
        self.attached_window: WindowInfo | None = None
        self._drag_offset: QPoint | None = None
        self._teach_steps: list[TeachStep] = []
        self._teach_header: str = ""
        self._teach_target_hwnd: int = 0
        self._teach_index: int = 0
        self._teach_req_seq: int = 0
        self._is_collapsed: bool = start_collapsed
        self._is_executing: bool = False
        self._pending_confirm: dict[str, Any] | None = None
        self._global_hotkey_registered: bool = False
        self._global_hotkey_id: int = 0x4758  # 'GX'
        self._teach_overlay = TeachOverlayWindow()

        self.setWindowTitle("glideX Floating Bar")
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)

        self._build_ui()
        self._apply_mode_visuals()
        if start_collapsed:
            self.collapse(executing=False, preserve_anchor=False)
        else:
            self.expand(preserve_anchor=False)
        self.position_bottom_right()

        self.ipc_message_received.connect(self._handle_ipc_message)
        self.local_reply_ready.connect(self._on_local_reply_ready)
        self.teach_arrow_ready.connect(self._on_teach_arrow_ready)

    @property
    def is_collapsed(self) -> bool:
        return self._is_collapsed

    @property
    def is_executing(self) -> bool:
        return self._is_executing

    def paintEvent(self, _event) -> None:  # noqa: N802
        """Explicitly clear the Win32 WS_EX_LAYERED alpha buffer every repaint so resized
        cards/buttons never leave stale ghost pixels on translucent desktop regions."""
        painter = QPainter(self)
        painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
        painter.fillRect(self.rect(), Qt.GlobalColor.transparent)
        painter.end()

    def _build_ui(self) -> None:
        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 10, 14, 10)
        outer.setSpacing(6)

        # Clean reply / Teach Mode card sits ABOVE the pill/orb (cohesive dark tech-purple theme)
        self.reply_card = _TechSurfaceFrame(radius=14.0, parent=self)
        self.reply_card.setObjectName("replyCard")
        self.reply_card.setMinimumWidth(340)
        self.reply_card.setMaximumWidth(480)
        reply_outer = QVBoxLayout(self.reply_card)
        reply_outer.setContentsMargins(15, 11, 11, 11)
        reply_outer.setSpacing(8)

        reply_top = QHBoxLayout()
        reply_top.setSpacing(8)

        self.reply_scroll = QScrollArea(self.reply_card)
        self.reply_scroll.setWidgetResizable(True)
        self.reply_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.reply_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.reply_scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.reply_scroll.setMinimumWidth(290)
        self.reply_scroll.setMaximumHeight(320)
        self.reply_scroll.setStyleSheet(
            """
            QScrollArea { background: transparent; border: none; }
            QScrollArea > QWidget > QWidget { background: transparent; }
            QScrollBar:vertical {
                background: transparent;
                width: 6px;
                margin: 2px 0 2px 2px;
            }
            QScrollBar::handle:vertical {
                background: rgba(168, 85, 247, 130);
                border-radius: 3px;
                min-height: 24px;
            }
            QScrollBar::handle:vertical:hover {
                background: rgba(192, 132, 252, 210);
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
                background: none;
            }
            QScrollBar::add-page:vertical, QScrollBar::sub-page:vertical {
                background: none;
            }
            """
        )

        self.reply_label = QLabel("", self.reply_scroll)
        self.reply_label.setWordWrap(True)
        self.reply_label.setFont(QFont("Segoe UI", 9))
        self.reply_label.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.reply_label.setStyleSheet(
            "color: #F1F5F9; background: transparent; border: none; padding-right: 4px;"
        )
        self.reply_scroll.setWidget(self.reply_label)
        reply_top.addWidget(self.reply_scroll, 1)

        dismiss_btn = QPushButton("×", self.reply_card)
        dismiss_btn.setFixedSize(20, 20)
        dismiss_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        dismiss_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        dismiss_btn.setStyleSheet(
            "QPushButton { background: transparent; color: #94A3B8; border: none; font-size: 14px; }"
            "QPushButton:hover { color: #E9D5FF; }"
        )
        dismiss_btn.clicked.connect(self.hide_reply)
        reply_top.addWidget(dismiss_btn, 0, Qt.AlignmentFlag.AlignTop)
        reply_outer.addLayout(reply_top)

        # Interactive Teach Mode step navigation bar (hidden for normal 1-line replies)
        self.teach_nav = QWidget(self.reply_card)
        self.teach_nav.setStyleSheet("background: transparent;")
        nav_layout = QHBoxLayout(self.teach_nav)
        nav_layout.setContentsMargins(0, 2, 0, 0)
        nav_layout.setSpacing(6)

        self.teach_progress_lbl = QLabel("", self.teach_nav)
        self.teach_progress_lbl.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
        self.teach_progress_lbl.setStyleSheet("color: #C084FC; background: transparent; border: none;")
        nav_layout.addWidget(self.teach_progress_lbl, 1)

        btn_css = (
            "QPushButton { background-color: #221B3A; color: #EDE9FE; border: 1px solid #6D28D9;"
            " border-radius: 7px; padding: 3px 12px; font-size: 11px; font-weight: 600; outline: none; }"
            "QPushButton:hover { background-color: #2F2452; border-color: #A855F7; color: #FFFFFF; }"
            "QPushButton:pressed { background-color: #3B2D66; }"
            "QPushButton:disabled { color: #5B5475; background-color: #181429; border-color: #2E2747; }"
        )
        self.prev_step_btn = QPushButton("‹ Prev", self.teach_nav)
        self.prev_step_btn.setFixedHeight(26)
        self.prev_step_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.prev_step_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.prev_step_btn.setStyleSheet(btn_css)
        self.prev_step_btn.clicked.connect(self.prev_teach_step)
        nav_layout.addWidget(self.prev_step_btn)

        self.next_step_btn = QPushButton("Next ›", self.teach_nav)
        self.next_step_btn.setFixedHeight(26)
        self.next_step_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.next_step_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.next_step_btn.setStyleSheet(btn_css)
        self.next_step_btn.clicked.connect(self.next_teach_step)
        nav_layout.addWidget(self.next_step_btn)

        self.teach_nav.hide()
        reply_outer.addWidget(self.teach_nav)

        # 1-click Human Confirmation row (shown ONLY for Banking/WhatsApp or destructive guards)
        self.confirm_row = QWidget(self.reply_card)
        self.confirm_row.setStyleSheet("background: transparent;")
        confirm_layout = QHBoxLayout(self.confirm_row)
        confirm_layout.setContentsMargins(0, 2, 0, 0)
        confirm_layout.setSpacing(6)

        allow_btn = QPushButton("Allow Once", self.confirm_row)
        allow_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        allow_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        allow_btn.setStyleSheet(
            "QPushButton { background: #064E3B; color: #A7F3D0; border: 1px solid #10B981; border-radius: 7px;"
            " padding: 3px 10px; font-size: 11px; font-weight: 600; }"
            "QPushButton:hover { background: #10B981; color: #FFFFFF; border-color: #34D399; }"
        )
        allow_btn.clicked.connect(self._approve_pending_confirm)
        confirm_layout.addWidget(allow_btn)

        deny_btn = QPushButton("Deny", self.confirm_row)
        deny_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        deny_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        deny_btn.setStyleSheet(
            "QPushButton { background: #450A0A; color: #FECACA; border: 1px solid #EF4444;"
            " border-radius: 7px; padding: 3px 10px; font-size: 11px; font-weight: 600; }"
            "QPushButton:hover { background: #EF4444; color: #FFFFFF; border-color: #F87171; }"
        )
        deny_btn.clicked.connect(self._deny_pending_confirm)
        confirm_layout.addWidget(deny_btn)
        confirm_layout.addStretch(1)

        self.confirm_row.hide()
        reply_outer.addWidget(self.confirm_row)

        self.reply_card.hide()
        outer.addWidget(self.reply_card, 0, Qt.AlignmentFlag.AlignRight)

        # Compact circular orb widget (visible when collapsed or executing a task)
        self.orb_btn = _CircularOrbButton(self)
        self.orb_btn.clicked.connect(self.expand)
        self.orb_btn.context_menu_requested.connect(self._open_orb_menu)
        outer.addWidget(self.orb_btn, 0, Qt.AlignmentFlag.AlignRight)

        # Expandable compact pill wrapper (hidden while collapsed/executing)
        self._pill_wrapper = QWidget(self)
        self._pill_wrapper.setFixedSize(460, 56)

        self.pill_frame = _TechSurfaceFrame(radius=23.0, parent=self._pill_wrapper)
        self.pill_frame.setGeometry(0, 8, 448, 46)
        self.pill_frame.setObjectName("glidePill")

        pill_layout = QHBoxLayout(self.pill_frame)
        pill_layout.setContentsMargins(10, 5, 7, 5)
        pill_layout.setSpacing(7)

        # Left '+' optional quick window-switcher button
        self.plus_btn = QPushButton("+", self.pill_frame)
        self.plus_btn.setFixedSize(28, 28)
        self.plus_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.plus_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.plus_btn.setToolTip("Optional: quick-switch focus to an open window")
        self.plus_btn.setStyleSheet(
            """
            QPushButton {
                background-color: transparent;
                color: #A78BFA;
                border: none;
                border-radius: 14px;
                font-size: 19px;
                font-weight: 400;
                padding-bottom: 2px;
            }
            QPushButton:hover {
                background-color: rgba(147, 51, 234, 48);
                color: #F3E8FF;
            }
            """
        )
        self.plus_btn.clicked.connect(self._open_window_picker)
        pill_layout.addWidget(self.plus_btn)

        # Clickable ACT / TEACH mode badge
        self.mode_badge = QPushButton("ACT", self.pill_frame)
        self.mode_badge.setFont(QFont("Segoe UI", 8, QFont.Weight.DemiBold))
        self.mode_badge.setFixedHeight(20)
        self.mode_badge.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.mode_badge.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.mode_badge.setToolTip("Click to toggle Act / Teach mode")
        self.mode_badge.clicked.connect(self.toggle_mode)
        pill_layout.addWidget(self.mode_badge)

        # Center borderless prompt input
        self.prompt_input = QLineEdit(self.pill_frame)
        self.prompt_input.setFont(QFont("Segoe UI", 10))
        self.prompt_input.setPlaceholderText("Tell glideX what to do on screen...")
        self.prompt_input.setStyleSheet(
            """
            QLineEdit {
                background: transparent;
                border: none;
                color: #F8FAFC;
                selection-background-color: #6D28D9;
                selection-color: #FFFFFF;
            }
            """
        )
        self.prompt_input.returnPressed.connect(self.submit_prompt)
        pill_layout.addWidget(self.prompt_input, 1)

        # Right circular Send (↑) button
        self.send_btn = _SendActionButton(self.pill_frame)
        self.send_btn.clicked.connect(self.submit_prompt)
        pill_layout.addWidget(self.send_btn)

        # Top-right circular '×' button (collapses to orb on normal click)
        self.close_btn = QPushButton("×", self._pill_wrapper)
        self.close_btn.setGeometry(434, 0, 22, 22)
        self.close_btn.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.close_btn.setCursor(QCursor(Qt.CursorShape.PointingHandCursor))
        self.close_btn.setToolTip("Minimize back to circular orb (Ctrl+Alt+Esc to quit)")
        self.close_btn.setStyleSheet(
            """
            QPushButton {
                background-color: #1A152E;
                color: #C4B5FD;
                border: 1px solid #6D28D9;
                border-radius: 11px;
                font-size: 13px;
                font-weight: 600;
                padding-bottom: 1px;
            }
            QPushButton:hover {
                background-color: #2E2452;
                border-color: #C084FC;
                color: #FFFFFF;
            }
            """
        )
        self.close_btn.clicked.connect(lambda: self.collapse(executing=False))

        outer.addWidget(self._pill_wrapper, 0, Qt.AlignmentFlag.AlignRight)
        self.adjustSize()

    def _keep_in_screen(self, right_x: int, bottom_y: int) -> None:
        """Anchor to the bottom-right corner so expanding opens leftward and collapsing stays tucked right."""
        self.adjustSize()
        app = QApplication.instance()
        x = right_x - self.width()
        y = bottom_y - self.height()
        if app is not None and app.primaryScreen() is not None:
            avail = app.primaryScreen().availableGeometry()
            x = max(avail.left() + 8, min(x, avail.right() - self.width() - 8))
            y = max(avail.top() + 8, min(y, avail.bottom() - self.height() - 8))
        self.move(x, y)

    def position_bottom_right(self) -> None:
        """Place the small circular orb neatly in the bottom-right corner above the taskbar."""
        self.adjustSize()
        app = QApplication.instance()
        if app is not None and app.primaryScreen() is not None:
            avail = app.primaryScreen().availableGeometry()
            x = avail.right() - self.width() - 16
            y = avail.bottom() - self.height() - 16
            self.move(x, y)

    def position_bottom_center(self) -> None:
        self.position_bottom_right()

    def position_top_center(self) -> None:
        self.position_bottom_right()

    def expand(self, preserve_anchor: bool = True) -> None:
        """Expand the small circular orb leftward into the compact pill chat box."""
        rx = self.x() + self.width()
        by = self.y() + self.height()
        self._is_collapsed = False
        self.orb_btn.hide()
        self._pill_wrapper.show()
        self.adjustSize()
        if preserve_anchor:
            self._keep_in_screen(rx, by)
        self.prompt_input.setFocus()

    def collapse(self, executing: bool = False, preserve_anchor: bool = True) -> None:
        """Collapse back into the small circular orb anchored at the bottom-right."""
        rx = self.x() + self.width()
        by = self.y() + self.height()
        self._is_collapsed = True
        self._is_executing = executing
        self._pill_wrapper.hide()
        if executing:
            self.reply_card.hide()
        self.orb_btn.set_state(self.mode, executing=executing)
        self.orb_btn.show()
        self.adjustSize()
        if preserve_anchor:
            self._keep_in_screen(rx, by)

    def set_executing(self, running: bool) -> None:
        """Update execution state: collapses to small pulsing circular orb while running."""
        self._is_executing = running
        self.orb_btn.set_state(self.mode, executing=running)
        if running and not self._is_collapsed:
            self.collapse(executing=True)

    def _apply_mode_visuals(self) -> None:
        self.send_btn.set_mode(self.mode)
        self.orb_btn.set_state(self.mode, executing=self._is_executing)
        win_label = (
            self.attached_window.title[:22]
            if self.attached_window is not None
            else None
        )
        if self.mode == SessionMode.TEACH:
            self.mode_badge.setText("TEACH")
            self.mode_badge.setStyleSheet(
                """
                QPushButton {
                    background-color: rgba(147, 51, 234, 65);
                    color: #E9D5FF;
                    border: 1px solid rgba(192, 132, 252, 175);
                    border-radius: 10px;
                    padding: 0 8px;
                }
                QPushButton:hover { background-color: rgba(147, 51, 234, 105); color: #FFFFFF; }
                """
            )
            placeholder = (
                f"Guide me on {win_label}..."
                if win_label
                else "Ask glideX to guide you..."
            )
        else:
            self.mode_badge.setText("ACT")
            self.mode_badge.setStyleSheet(
                """
                QPushButton {
                    background-color: rgba(124, 58, 237, 42);
                    color: #C4B5FD;
                    border: 1px solid rgba(139, 92, 246, 140);
                    border-radius: 10px;
                    padding: 0 8px;
                }
                QPushButton:hover { background-color: rgba(124, 58, 237, 82); color: #F5F3FF; }
                """
            )
            placeholder = (
                f"Do in {win_label}..."
                if win_label
                else "Tell glideX what to do..."
            )
        self.prompt_input.setPlaceholderText(placeholder)

    def set_mode(self, mode: SessionMode, notify_ipc: bool = True) -> None:
        self.mode = mode
        if notify_ipc:
            self._user_set_mode = True
        self.policy.set_mode(mode)
        self._apply_mode_visuals()
        if notify_ipc and self.ipc_client is not None:
            self.ipc_client.send({"type": "mode_changed", "mode": mode.value})

    def toggle_mode(self) -> None:
        new_mode = SessionMode.ACT if self.mode == SessionMode.TEACH else SessionMode.TEACH
        self.set_mode(new_mode, notify_ipc=True)

    def _open_orb_menu(self, global_pos: QPoint) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            """
            QMenu {
                background-color: #151125;
                color: #F1F5F9;
                border: 1px solid #6D28D9;
                border-radius: 10px;
                padding: 6px;
            }
            QMenu::item { padding: 6px 14px; border-radius: 6px; }
            QMenu::item:selected { background-color: #2E2452; color: #FFFFFF; }
            """
        )
        act_open = menu.addAction("Open command box")
        act_open.triggered.connect(self.expand)
        next_mode = "Teach" if self.mode == SessionMode.ACT else "Act"
        act_toggle = menu.addAction(f"Switch to {next_mode} mode")
        act_toggle.triggered.connect(self.toggle_mode)
        menu.addSeparator()
        act_stop = menu.addAction("Stop & Close glideX (Ctrl+Alt+Esc)")
        act_stop.triggered.connect(self.trigger_emergency_stop)
        menu.exec(global_pos)

    def _open_window_picker(self) -> None:
        menu = QMenu(self)
        menu.setStyleSheet(
            """
            QMenu {
                background-color: #151125;
                color: #F1F5F9;
                border: 1px solid #6D28D9;
                border-radius: 10px;
                padding: 6px;
            }
            QMenu::item { padding: 6px 14px; border-radius: 6px; }
            QMenu::item:selected { background-color: #2E2452; color: #FFFFFF; }
            """
        )

        windows = list_visible_windows(policy=self.policy, include_blocked=False)
        if not windows:
            empty_act = menu.addAction("No eligible windows found")
            empty_act.setEnabled(False)
        else:
            for win in windows[:15]:
                prefix = "✓ " if (self.attached_window and self.attached_window.hwnd == win.hwnd) else ""
                label = f"{prefix}{win.title[:44]}  ({win.process_name})"
                act = menu.addAction(label)
                act.triggered.connect(lambda _checked=False, w=win: self.approve_window(w))

        menu.addSeparator()
        stop_act = menu.addAction("Stop & Close glideX")
        stop_act.triggered.connect(self.trigger_emergency_stop)

        menu.exec(self.plus_btn.mapToGlobal(QPoint(0, -140)))

    def approve_window(self, window: WindowInfo) -> None:
        decision = self.policy.approve_window(window)
        if not decision.allowed:
            self.show_reply(f"Blocked: {decision.reason}")
            return
        self.attached_window = window
        self._apply_mode_visuals()
        if self.ipc_client is not None:
            self.ipc_client.send({"type": "window_approved", "hwnd": window.hwnd})

    def revoke_window(self) -> None:
        self.attached_window = None
        self.policy.revoke_window()
        self._teach_steps = []
        self._apply_mode_visuals()
        if self.ipc_client is not None:
            self.ipc_client.send({"type": "window_revoked"})

    def _on_local_reply_ready(self, reply: str) -> None:
        self.set_executing(False)
        if reply:
            self.show_reply(reply)

    def _answer_standalone_async(self, command: str) -> None:
        """Execute command live on screen (ACT) or guide (TEACH) when running standalone."""
        try:
            boot = ensure_ollama_ready(
                base_url=self.config.ollama_url,
                preferred_model=self.config.ollama_model,
                auto_start=True,
                auto_pull=False,
                wait_seconds=4.0,
            )
            llm: LocalLLMBackend = (
                OllamaBackend(self.config.ollama_url, boot.active_model, timeout=12.0)
                if (boot.running and boot.active_model)
                else DeterministicBackend()
            )

            def _active_win() -> WindowInfo | None:
                fg = get_foreground_window(policy=self.policy)
                if fg is not None and not fg.title.startswith(("glideX Floating Bar", "Glide MCP")):
                    return fg
                if self.attached_window is not None:
                    return self.attached_window
                wins = list_visible_windows(policy=self.policy, include_blocked=False)
                return wins[0] if wins else None

            def _get_snap() -> UISnapshot | None:
                w = _active_win()
                if w is None:
                    return None
                if not self.policy.check_window_sensitivity(w).allowed:
                    return UISnapshot(window=w, elements=[])
                return extract_uia_snapshot(w, max_depth=8, max_elements=60, max_ms=160.0)

            executor = BatchExecutor(
                policy=self.policy,
                config=self.config,
                foreground_fn=_active_win,
            )
            agent = DirectOnScreenAgent(
                policy=self.policy,
                executor=executor,
                llm_getter=lambda: llm,
                snapshot_getter=_get_snap,
            )
            reply, _res = agent.handle_command(command)
            self.local_reply_ready.emit(reply)
        except Exception as exc:
            self.local_reply_ready.emit(f"Execution error: {exc}")

    def submit_prompt(self) -> str | None:
        text = self.prompt_input.text().strip()
        if not text:
            return None
        self.prompt_input.clear()

        # Collapse immediately back to the small circular orb while executing!
        self.collapse(executing=True)

        if self.ipc_client is not None:
            self.ipc_client.send({"type": "user_prompt", "text": text, "mode": self.mode.value})
            return text

        threading.Thread(
            target=self._answer_standalone_async,
            args=(text,),
            daemon=True,
        ).start()
        return text

    def _approve_pending_confirm(self) -> None:
        info = self._pending_confirm
        self._pending_confirm = None
        self.confirm_row.hide()
        self.hide_reply()
        if info and self.ipc_client is not None:
            self.ipc_client.send(
                {
                    "type": "human_confirmed",
                    "kind": info.get("kind", ""),
                    "hwnd": info.get("hwnd", 0),
                }
            )

    def _deny_pending_confirm(self) -> None:
        self._pending_confirm = None
        self.confirm_row.hide()
        self.hide_reply()

    def _register_global_kill_hotkey(self) -> None:
        """Register true OS-wide Ctrl+Alt+Esc emergency stop hotkey via Win32 RegisterHotKey."""
        if sys.platform != "win32" or self._global_hotkey_registered:
            return
        try:
            # MOD_ALT (0x0001) | MOD_CONTROL (0x0002) | MOD_NOREPEAT (0x4000), VK_ESCAPE (0x1B)
            hwnd = int(self.winId())
            if ctypes.windll.user32.RegisterHotKey(hwnd, self._global_hotkey_id, 0x0001 | 0x0002 | 0x4000, 0x1B):
                self._global_hotkey_registered = True
        except Exception:
            pass

    def _unregister_global_kill_hotkey(self) -> None:
        if sys.platform != "win32" or not self._global_hotkey_registered:
            return
        try:
            ctypes.windll.user32.UnregisterHotKey(int(self.winId()), self._global_hotkey_id)
        except Exception:
            pass
        self._global_hotkey_registered = False

    def showEvent(self, event) -> None:  # noqa: N802
        super().showEvent(event)
        self._register_global_kill_hotkey()

    def closeEvent(self, event) -> None:  # noqa: N802
        self._unregister_global_kill_hotkey()
        self._teach_overlay.clear_steps()
        super().closeEvent(event)

    def nativeEvent(self, event_type, message):  # noqa: N802
        """Intercept OS-wide WM_HOTKEY (0x0312) for Ctrl+Alt+Esc even when other apps have focus."""
        if sys.platform == "win32" and event_type == b"windows_generic_MSG":
            try:
                import ctypes.wintypes as wt

                msg = wt.MSG.from_address(int(message))
                if msg.message == 0x0312 and int(msg.wParam) == self._global_hotkey_id:
                    self.trigger_pause_redirect()
                    return True, 0
            except Exception:
                pass
        return super().nativeEvent(event_type, message)

    def show_reply(self, message: str, keep_teach_nav: bool = False) -> None:
        rx = self.x() + self.width()
        by = self.y() + self.height()
        if not keep_teach_nav:
            self.teach_nav.hide()
        self.reply_label.setText(message)
        # Dynamically expand width & height for longer guides; scroll ONLY when exceeding 300px!
        is_long = len(message) > 120 or "\n" in message or keep_teach_nav
        card_w = 468 if is_long else 360
        text_w = card_w - 64
        self.reply_card.setFixedWidth(card_w)
        self.reply_scroll.setMinimumWidth(text_w)
        fm = QFontMetrics(self.reply_label.font())
        bound = fm.boundingRect(
            QRect(0, 0, text_w - 10, 4000),
            Qt.TextFlag.TextWordWrap,
            message,
        )
        content_h = bound.height() + 14
        max_h = 300
        needs_scroll = content_h > max_h
        self.reply_scroll.setVerticalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAsNeeded
            if needs_scroll
            else Qt.ScrollBarPolicy.ScrollBarAlwaysOff
        )
        self.reply_scroll.setFixedHeight(max(24, min(max_h, content_h)))
        self.reply_scroll.verticalScrollBar().setValue(0)
        self.reply_card.show()
        if self.reply_card.layout() is not None:
            self.reply_card.layout().invalidate()
            self.reply_card.layout().activate()
        self.reply_card.updateGeometry()
        if self.layout() is not None:
            self.layout().invalidate()
            self.layout().activate()
        self._keep_in_screen(rx, by)
        self.reply_card.update()
        self.update()

    def hide_reply(self) -> None:
        rx = self.x() + self.width()
        by = self.y() + self.height()
        self.teach_nav.hide()
        self.reply_card.hide()
        self._teach_overlay.clear_steps()
        if self.layout() is not None:
            self.layout().invalidate()
            self.layout().activate()
        self._keep_in_screen(rx, by)
        self.update()

    def _render_current_teach_step(self) -> None:
        if not self._teach_steps:
            self.teach_nav.hide()
            self._teach_overlay.clear_steps()
            return
        total = len(self._teach_steps)
        self._teach_index = max(0, min(self._teach_index, total - 1))
        step = self._teach_steps[self._teach_index]
        title_part = f"{step.title}: " if step.title else ""
        lines: list[str] = []
        if self._teach_header and self._teach_index == 0:
            lines.append(self._teach_header)
        lines.append(f"{step.step_number}. {title_part}{step.instruction}")

        if total > 1:
            self.teach_progress_lbl.setText(f"Teach Step {self._teach_index + 1} of {total}")
            self.prev_step_btn.setEnabled(self._teach_index > 0)
            self.next_step_btn.setEnabled(self._teach_index < total - 1)
            self.teach_nav.show()
        else:
            self.teach_nav.hide()
        self.show_reply("\n".join(lines), keep_teach_nav=(total > 1))

        # Immediately clear any previous step's arrow before scrolling to the next target so
        # stale boxes NEVER linger over shifting page content!
        self._teach_req_seq += 1
        req_seq = self._teach_req_seq
        if step.target_name and self._teach_target_hwnd:
            self._teach_overlay.clear_steps()
            hwnd_snap = self._teach_target_hwnd
            name_snap = step.target_name
            hint_bb = step.bbox
            step_copy = step.model_copy()

            def _resolve_async() -> None:
                fresh_bb = scroll_element_into_view_and_locate(
                    hwnd_snap, name_snap, hint_bbox=hint_bb
                )
                if fresh_bb is not None:
                    step_copy.bbox = fresh_bb
                self.teach_arrow_ready.emit(req_seq, step_copy)

            threading.Thread(target=_resolve_async, daemon=True).start()
        elif step.bbox is not None:
            self._teach_overlay.set_steps(
                [step],
                target_hwnd=self._teach_target_hwnd,
                bar_hwnd=int(self.winId()),
            )
        else:
            self._teach_overlay.clear_steps()

    def _on_teach_arrow_ready(self, req_seq: int, step: TeachStep) -> None:
        if req_seq != self._teach_req_seq or not self._teach_steps:
            return
        if step.bbox is not None:
            self._teach_overlay.set_steps(
                [step],
                target_hwnd=self._teach_target_hwnd,
                bar_hwnd=int(self.winId()),
            )
        else:
            self._teach_overlay.clear_steps()

    def next_teach_step(self) -> None:
        if self._teach_index + 1 < len(self._teach_steps):
            self._teach_index += 1
            self._render_current_teach_step()

    def prev_teach_step(self) -> None:
        if self._teach_index > 0:
            self._teach_index -= 1
            self._render_current_teach_step()

    def show_teach_steps(
        self,
        steps: list[TeachStep],
        header: str = "",
        target_hwnd: int = 0,
    ) -> None:
        self._teach_steps = list(steps)
        self._teach_header = header
        self._teach_target_hwnd = int(target_hwnd or 0)
        self._teach_index = 0
        if self._teach_steps:
            self.set_executing(False)
            self._render_current_teach_step()

    def clear_teach_steps(self) -> None:
        self._teach_steps = []
        self._teach_header = ""
        self._teach_target_hwnd = 0
        self._teach_index = 0
        self.hide_reply()

    def trigger_pause_redirect(self, message: str = "") -> None:
        """Pause active execution mid-step and pop open the orb so user can type a redirect."""
        self.policy.trigger_pause("User pressed Ctrl+Alt+Esc")
        self.set_executing(False)
        self.expand()
        self.show_reply(
            message
            or "Paused (Ctrl+Alt+Esc) — type a new instruction to redirect, or click × to stop."
        )
        if self.ipc_client is not None:
            self.ipc_client.send({"type": "pause_redirect", "reason": "Ctrl+Alt+Esc"})

    def trigger_emergency_stop(self) -> None:
        self.policy.trigger_kill_switch("User stopped Glide")
        self.attached_window = None
        self._teach_steps = []
        self._teach_overlay.clear_steps()
        if self.ipc_client is not None:
            self.ipc_client.send({"type": "kill_switch", "reason": "Floating orb stop"})
            self.ipc_client.send({"type": "bar_closed"})
            self.ipc_client.close()
        self.close()

    def _handle_ipc_message(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "task_state":
            self.set_executing(bool(msg.get("running")))
        elif mtype == "session_update":
            if "mode" in msg and not self._user_set_mode:
                try:
                    self.set_mode(SessionMode(msg["mode"]), notify_ipc=False)
                except ValueError:
                    pass
            if msg.get("approved_window"):
                self.attached_window = WindowInfo(**msg["approved_window"])
                self._apply_mode_visuals()
            elif msg.get("approved_window") is None and "approved_window" in msg:
                self.attached_window = None
                self._apply_mode_visuals()
        elif mtype == "show_teach_overlay":
            raw_steps = msg.get("steps") or []
            steps = [TeachStep(**s) for s in raw_steps]
            self.show_teach_steps(
                steps,
                header=str(msg.get("header") or ""),
                target_hwnd=int(msg.get("target_hwnd") or 0),
            )
        elif mtype == "clear_teach_overlay":
            self.clear_teach_steps()
        elif mtype == "request_human_confirm":
            self._pending_confirm = dict(msg)
            self.set_executing(False)
            self.confirm_row.show()
            self.show_reply(str(msg.get("detail") or "Confirm restricted action?"), keep_teach_nav=False)
        elif mtype == "paused_for_redirect":
            self.set_executing(False)
            self.expand()
            self.show_reply(
                str(
                    msg.get("message")
                    or "Paused (Ctrl+Alt+Esc) — type a new instruction to redirect, or click × to stop."
                )
            )
        elif mtype == "show_reply":
            self.set_executing(False)
            text = str(msg.get("message") or "")
            if text:
                self.show_reply(text)
        elif mtype == "close_bar":
            self._teach_steps = []
            self.close()

    # Shared smooth drag helpers (works for both circular orb & expanded pill)
    def _begin_drag(self, global_pos: QPoint) -> None:
        self._drag_offset = global_pos - self.frameGeometry().topLeft()

    def _continue_drag(self, global_pos: QPoint) -> None:
        if self._drag_offset is not None:
            self.move(global_pos - self._drag_offset)

    def _end_drag(self) -> None:
        self._drag_offset = None

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            self._begin_drag(event.globalPosition().toPoint())
            event.accept()

    def mouseMoveEvent(self, event) -> None:  # noqa: N802
        if self._drag_offset is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            self._continue_drag(event.globalPosition().toPoint())
            event.accept()

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802
        self._end_drag()
        event.accept()

    def keyPressEvent(self, event) -> None:  # noqa: N802
        mods = event.modifiers()
        if (
            event.key() == Qt.Key.Key_Escape
            and (mods & Qt.KeyboardModifier.ControlModifier)
            and (mods & Qt.KeyboardModifier.AltModifier)
        ):
            self.trigger_pause_redirect()
            return
        if event.key() == Qt.Key.Key_Escape and not self._is_collapsed:
            self.collapse(executing=False)
            return
        super().keyPressEvent(event)


def main() -> None:
    parser = argparse.ArgumentParser(description="glideX Floating Orb & Chat Pill UI")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--token", default="")
    parser.add_argument("--mode", default="act", choices=["teach", "act"])
    args = parser.parse_args()

    app = QApplication(sys.argv)
    app.setQuitOnLastWindowClosed(True)

    cfg = GlideConfig()
    if args.port == 0 and cfg.auto_start_ollama:
        threading.Thread(
            target=ensure_ollama_ready,
            kwargs={
                "base_url": cfg.ollama_url,
                "preferred_model": cfg.ollama_model,
                "auto_start": True,
                "auto_pull": False,
            },
            daemon=True,
        ).start()

    # Start as compact circular orb at bottom-center of screen
    bar = GlideFloatingBar(initial_mode=SessionMode(args.mode), config=cfg, start_collapsed=True)

    if args.port > 0 and args.token:
        client = LocalIPCClient(
            host=args.host,
            port=args.port,
            token=args.token,
            on_message=lambda msg: bar.ipc_message_received.emit(msg),
            on_disconnect=lambda: bar.ipc_message_received.emit({"type": "close_bar"}),
        )
        if client.connect():
            bar.ipc_client = client
        else:
            # Parent MCP server already gone — exit cleanly instead of leaving an orphan orb
            sys.exit(0)

    bar.show()
    sys.exit(app.exec())


if __name__ == "__main__":
    main()
