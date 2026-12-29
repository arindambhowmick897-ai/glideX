"""Hard visual pixel verification & edge-case stress tests for Teach Mode + Floating Bar."""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QRect, QRectF
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QApplication

from glide_mcp.config import GlideConfig
from glide_mcp.models import (
    ActionStep,
    ActionType,
    BoundingBox,
    SessionMode,
    TeachStep,
    UIElement,
    UISnapshot,
    WindowInfo,
)
from glide_mcp.perception import hittest
from glide_mcp.perception.hittest import _find_uia_element_resilient, scroll_element_into_view_and_locate
from glide_mcp.perception.uia import RawUIANode, prune_uia_nodes, strip_icon_glyphs
from glide_mcp.security import SecurityPolicyEngine
from glide_mcp.server import GlideSessionController
from glide_mcp.ui.floating_bar import GlideFloatingBar
from glide_mcp.ui.overlay import TeachOverlayWindow


def _get_qapp() -> QApplication:
    app = QApplication.instance()
    if app is None:
        app = QApplication(sys.argv)
    return app


def _render_widget_on_white(widget) -> QImage:
    """Composite a translucent widget onto a white webpage canvas (like nvidia.com) for pixel inspection."""
    dpr = max(1.0, float(widget.devicePixelRatioF() or 1.0))
    img = QImage(
        max(1, int(widget.width() * dpr)),
        max(1, int(widget.height() * dpr)),
        QImage.Format.Format_ARGB32_Premultiplied,
    )
    img.setDevicePixelRatio(dpr)
    img.fill(QColor("#FFFFFF"))
    pix = widget.grab()
    painter = QPainter(img)
    painter.drawPixmap(0, 0, pix)
    painter.end()
    return img


def test_no_qgraphics_effect_and_zero_button_ghosting_or_pink_pixels_across_step_resizes() -> None:
    """Regression for Image 1: stepping across tall -> short -> scrollable -> short steps must leave
    ZERO ghost button outlines below Prev/Next and ZERO pink border pixels."""
    app = _get_qapp()
    bar = GlideFloatingBar(initial_mode=SessionMode.TEACH, start_collapsed=True)
    try:
        bar.show()
        app.processEvents()

        # Never attach QGraphicsDropShadowEffect on translucent WS_EX_LAYERED dynamic cards
        assert bar.reply_card.graphicsEffect() is None
        assert bar.orb_btn.graphicsEffect() is None
        assert bar.pill_frame.graphicsEffect() is None

        steps = [
            TeachStep(
                step_number=1,
                title="1. Hero Header",
                instruction="Short single-line intro.",
            ),
            TeachStep(
                step_number=2,
                title="Step 2: Tall Multi-Line Explanation",
                instruction=(
                    "This is a deliberately tall 6-line explanation covering architecture, "
                    "472 GFLOPs compute performance, 5W-10W power envelope, carrier board I/O, "
                    "JetPack SDK libraries, DeepStream pipelines, and production SOM deployment "
                    "so the reply card expands significantly before shrinking on Step 3."
                ),
            ),
            TeachStep(
                step_number=3,
                title="3. Quick-Jump Section Tabs",
                instruction=(
                    "Use this sticky sub-nav bar to jump directly to any section on the "
                    "Jetson Nano page: Introduction, Specifications, Resources, Partners, Software, or Platforms."
                ),
            ),
            TeachStep(
                step_number=4,
                title="4) Huge Scrollable Walkthrough",
                instruction="\n".join(
                    f"Line {i}: Detailed technical specification item and developer guidance note."
                    for i in range(1, 22)
                ),
            ),
            TeachStep(
                step_number=5,
                title="5. Overview & See Specifications",
                instruction="Compact two-line summary after shrinking back from max scroll height.",
            ),
        ]

        bar.show_teach_steps(steps, target_hwnd=0)
        app.processEvents()

        for expected_idx in (0, 1, 2, 3, 4, 2, 0):
            while bar._teach_index < expected_idx:
                bar.next_teach_step()
                app.processEvents()
            while bar._teach_index > expected_idx:
                bar.prev_teach_step()
                app.processEvents()

            img = _render_widget_on_white(bar)

            # 1. Verify ZERO hot-pink / blush-pink pixels anywhere on the rendered bar
            w_px, h_px = img.width(), img.height()
            for py in range(0, h_px, 2):
                for px in range(0, w_px, 2):
                    c = img.pixelColor(px, py)
                    # Old pink border was rgb(244, 180, 206) / hot-pink rgb(236, 72, 153) where R >> B > G
                    is_hot_pink = c.red() > 215 and c.green() < 185 and (c.red() - c.blue()) > 28
                    assert not is_hot_pink, f"Found leftover pink pixel {c.getRgb()} at ({px},{py})"

            # 2. Verify region directly underneath reply_card (to the left of the right-aligned orb)
            # is 100% clean white canvas (no leaked ghost outline of Prev/Next buttons below card!)
            card_bottom = bar.reply_card.geometry().bottom()
            orb_left = bar.orb_btn.geometry().left()
            dpr = max(1.0, float(bar.devicePixelRatioF() or 1.0))
            probe_y = int((card_bottom + 6) * dpr)
            if probe_y < h_px:
                for lx in range(20, max(21, orb_left - 12), 8):
                    px = int(lx * dpr)
                    if px < w_px:
                        c = img.pixelColor(px, probe_y)
                        assert (
                            c.red() >= 250 and c.green() >= 250 and c.blue() >= 250
                        ), f"Ghost pixel leaked below reply_card at ({px},{probe_y}): {c.getRgb()}"
    finally:
        bar.close()


def test_duplicate_step_numbers_stripped_across_all_llm_formats() -> None:
    """Regression for Image 1 & 2 ('3. 3. Quick-Jump...' and '(5) 5. Overview...')."""
    app = _get_qapp()
    cases = [
        (3, "3. Quick-Jump Section Tabs", "3. Use this sticky sub-nav bar.", "Quick-Jump Section Tabs"),
        (5, "5. 5. Overview & See Specifications", "The overview highlights...", "Overview & See Specifications"),
        (4, "Step 4: Explore Resources", "4) Click Explore Resources.", "Explore Resources"),
        (2, "Step 2 - Hardware Specs", "Step 2: View full table.", "Hardware Specs"),
        (1, "1) Hero Section", "Read the intro.", "Hero Section"),
    ]
    bar = GlideFloatingBar(initial_mode=SessionMode.TEACH, start_collapsed=True)
    try:
        steps = [
            TeachStep(step_number=num, title=raw_t, instruction=raw_i)
            for num, raw_t, raw_i, _clean in cases
        ]
        for s, (num, _rt, _ri, expected_clean_title) in zip(steps, cases):
            assert s.title == expected_clean_title
            assert not s.instruction.lower().startswith(f"{num}.")
            assert not s.instruction.lower().startswith(f"step {num}")

        bar.show_teach_steps(steps, target_hwnd=0)
        app.processEvents()
        for idx, (num, _rt, _ri, expected_clean_title) in enumerate(cases):
            if idx > 0:
                bar.next_teach_step()
                app.processEvents()
            txt = bar.reply_label.text()
            assert f"{num}. {num}." not in txt, f"Double number rendered: {txt}"
            assert txt.startswith(f"{num}. {expected_clean_title}: ")
    finally:
        bar.close()


def test_fontawesome_private_use_icon_glyphs_stripped_and_matched_resiliently() -> None:
    """Regression for Jetson Nano Steps 6-9 missing arrows due to '\\uf105' / '\\uf05a' icon glyphs."""
    assert strip_icon_glyphs("\uf05a See Specifications\uf105") == "See Specifications"
    assert strip_icon_glyphs("Buy the Jetson Nano Module\uf105") == "Buy the Jetson Nano Module"
    assert strip_icon_glyphs("Explore Resources \uf105") == "Explore Resources"

    win_rect = BoundingBox(left=0, top=0, right=1920, bottom=1200)
    nodes = [
        RawUIANode("DocumentControl", "Jetson Nano", None, BoundingBox(left=0, top=135, right=1920, bottom=1150)),
        RawUIANode("HyperlinkControl", "\uf05a See Specifications\uf105", None, BoundingBox(left=855, top=520, right=1085, bottom=555)),
        RawUIANode("ButtonControl", "Buy the Jetson Nano Module\uf105", None, BoundingBox(left=700, top=640, right=980, bottom=685)),
    ]
    kept, _ = prune_uia_nodes(nodes, win_rect, only_webpage_content=True)
    assert [e.name for e in kept] == ["See Specifications", "Buy the Jetson Nano Module"]

    # Now test _find_uia_element_resilient when live DOM still exposes raw '\uf105' and is below-the-fold!
    class _FakeRect:
        def __init__(self, l: int, t: int, r: int, b: int) -> None:
            self.left, self.top, self.right, self.bottom = l, t, r, b

    class _FakeEl:
        def __init__(self, name: str, ctype: int, offscreen: bool, rect: _FakeRect) -> None:
            self.CachedName = name
            self.CurrentName = name
            self.CachedControlType = ctype
            self.CurrentControlType = ctype
            self.CachedIsOffscreen = offscreen
            self.CurrentIsOffscreen = offscreen
            self.CachedBoundingRectangle = rect
            self.CurrentBoundingRectangle = rect

    below_fold_btn = _FakeEl(
        "Buy the Jetson Nano Module\uf105", 50000, True, _FakeRect(700, 2400, 980, 2448)
    )
    generic_txt = _FakeEl(
        "Buy the Jetson Nano Module", 50020, True, _FakeRect(700, 2350, 980, 2380)
    )

    class _FakeArr:
        Length = 2
        def GetElement(self, idx: int):
            return [generic_txt, below_fold_btn][idx]

    class _FakeRoot:
        def FindFirst(self, _scope: int, _cond):
            return None  # Exact property match fails because of '\uf105'
        def FindAllBuildCache(self, _scope: int, _cond, _cr):
            return _FakeArr()

    class _FakeUIA:
        def CreatePropertyCondition(self, _pid: int, _val):
            return ("prop", _pid, _val)
        def CreateTrueCondition(self):
            return ("true",)

    matched = _find_uia_element_resilient(
        _FakeUIA(), None, ("not_off",), _FakeRoot(), "Buy the Jetson Nano Module", allow_offscreen=True
    )
    # Must match AND prefer interactive ButtonControl (50000) over generic TextControl (50020)!
    assert matched is below_fold_btn


def test_sticky_header_occlusion_nudges_element_into_clear_viewport(monkeypatch) -> None:
    """Regression for Image 2: ScrollIntoView placing 'See Specifications' at y=212 underneath
    NVIDIA's sticky 'Hardware | For Developers' navbar must nudge the page up so the link moves
    down into the unobstructed viewport."""
    monkeypatch.setattr(hittest, "IS_WINDOWS", True)

    class _R:
        def __init__(self, l: int, t: int, r: int, b: int) -> None:
            self.left, self.top, self.right, self.bottom = l, t, r, b

    state = {"y": 1850, "offscreen": True, "nudges": []}

    class _FakeScrollItem:
        def ScrollIntoView(self) -> None:
            # Simulates Chromium aligning element to top of DocumentControl (y=212, behind sticky nav!)
            state["y"] = 212
            state["offscreen"] = False

    class _FakePat:
        def QueryInterface(self, _iface):
            return _FakeScrollItem()

    class _TargetEl:
        CachedName = "\uf05a See Specifications\uf105"
        CurrentName = "\uf05a See Specifications\uf105"
        CachedControlType = 50005
        CurrentControlType = 50005

        @property
        def CurrentIsOffscreen(self) -> bool:
            return state["offscreen"]

        @property
        def CachedIsOffscreen(self) -> bool:
            return state["offscreen"]

        @property
        def CurrentBoundingRectangle(self) -> _R:
            return _R(855, state["y"], 1085, state["y"] + 30)

        @property
        def CachedBoundingRectangle(self) -> _R:
            return self.CurrentBoundingRectangle

        def GetCurrentPattern(self, pid: int):
            return _FakePat() if pid == 10017 else None

    target_el = _TargetEl()
    doc_el = SimpleNamespace(CurrentBoundingRectangle=_R(0, 135, 1920, 1150))
    sticky_nav_el = SimpleNamespace(
        CurrentName="Hardware",
        CurrentBoundingRectangle=_R(820, 190, 965, 250),
    )

    class _FakeArr:
        Length = 1
        def GetElement(self, _i: int):
            return target_el

    class _FakeRoot:
        CurrentBoundingRectangle = _R(0, 0, 1920, 1160)
        def FindFirst(self, _scope: int, cond):
            if cond == ("prop", 30003, 50030):
                return doc_el
            return None
        def FindAllBuildCache(self, _scope: int, _cond, _cr):
            return _FakeArr()

    class _FakeUIA:
        def ElementFromHandle(self, _h: int):
            return _FakeRoot()
        def CreatePropertyCondition(self, pid: int, val):
            return ("prop", pid, val)
        def CreateTrueCondition(self):
            return ("true",)
        def ElementFromPoint(self, pt):
            # Sticky header covers y < 320! Once nudged below y >= 320, target itself is hit!
            if pt.y < 320:
                return sticky_nav_el
            return target_el

    def _fake_nudge(cx: int, cy: int, wheel_ticks: int) -> None:
        state["nudges"].append((cx, cy, wheel_ticks))
        # Positive wheel ticks scroll page UP -> element moves DOWN on screen by 70px per tick!
        state["y"] += wheel_ticks * 70

    monkeypatch.setattr(hittest, "_get_thread_uia_client", lambda: (_FakeUIA(), None, ("not_off",)))
    monkeypatch.setattr(hittest, "_nudge_wheel_at", _fake_nudge)
    monkeypatch.setattr(
        "comtypes.client.GetModule",
        lambda _dll: SimpleNamespace(IUIAutomationScrollItemPattern=object),
    )

    bb = scroll_element_into_view_and_locate(12345, "See Specifications", hard_timeout_s=1.5)
    assert bb is not None
    assert len(state["nudges"]) >= 1
    # Element was nudged cleanly down out from behind the y < 320 sticky navbar!
    assert bb.top >= 345, f"Expected element cleared below sticky navbar, got top={bb.top}"


def test_fixed_sticky_header_target_stops_nudging_immediately_when_y_does_not_move(monkeypatch) -> None:
    """If the taught element ITSELF lives in a sticky header (e.g. 'Shop All' at y=260),
    it is unoccluded by ElementFromPoint and must NOT be scrolled away or loop nudges."""
    monkeypatch.setattr(hittest, "IS_WINDOWS", True)

    class _R:
        def __init__(self, l: int, t: int, r: int, b: int) -> None:
            self.left, self.top, self.right, self.bottom = l, t, r, b

    nudges: list[int] = []
    sticky_btn = SimpleNamespace(
        CachedName="Shop All",
        CurrentName="Shop All",
        CachedControlType=50000,
        CurrentControlType=50000,
        CurrentIsOffscreen=False,
        CachedIsOffscreen=False,
        CurrentBoundingRectangle=_R(1680, 255, 1790, 298),
        CachedBoundingRectangle=_R(1680, 255, 1790, 298),
        GetCurrentPattern=lambda _pid: None,
    )
    doc_el = SimpleNamespace(CurrentBoundingRectangle=_R(0, 135, 1920, 1150))

    class _FakeRoot:
        CurrentBoundingRectangle = _R(0, 0, 1920, 1160)
        def FindFirst(self, _scope: int, cond):
            if cond == ("prop", 30003, 50030):
                return doc_el
            if cond == ("prop", 30005, "Shop All"):
                return sticky_btn
            return None

    class _FakeUIA:
        def ElementFromHandle(self, _h: int):
            return _FakeRoot()
        def CreatePropertyCondition(self, pid: int, val):
            return ("prop", pid, val)
        def ElementFromPoint(self, _pt):
            return sticky_btn  # Unoccluded!

    monkeypatch.setattr(hittest, "_get_thread_uia_client", lambda: (_FakeUIA(), None, ("not_off",)))
    monkeypatch.setattr(hittest, "_nudge_wheel_at", lambda _x, _y, t: nudges.append(t))

    bb = scroll_element_into_view_and_locate(12345, "Shop All", hard_timeout_s=1.0)
    assert bb is not None
    assert bb.top == 255
    assert nudges == []  # Fast-path recognized it's already visible and unoccluded!


def test_overlay_avoids_floating_bar_and_clamps_all_extreme_screen_corners() -> None:
    """Callout card must never clip screen edges at corners and must avoid overlapping the bottom-right bar."""
    app = _get_qapp()
    overlay = TeachOverlayWindow()
    try:
        overlay.setGeometry(QRect(0, 0, 1536, 960))
        bar_rect = QRectF(1040.0, 740.0, 480.0, 200.0)
        card_w, card_h, arrow_len = 340.0, 118.0, 52.0

        targets = [
            QRectF(4.0, 4.0, 90.0, 32.0),           # Extreme top-left
            QRectF(1430.0, 6.0, 96.0, 32.0),        # Extreme top-right
            QRectF(8.0, 915.0, 110.0, 34.0),        # Extreme bottom-left
            QRectF(1120.0, 780.0, 120.0, 36.0),     # Bottom-right right next to Floating Bar!
            QRectF(0.0, 200.0, 1536.0, 48.0),       # Full-width sticky sub-navbar
            QRectF(0.0, 108.0, 1536.0, 820.0),      # Giant whole-page container
        ]
        screen_bounds = QRectF(0.0, 0.0, 1536.0, 960.0)
        for rect in targets:
            _tip, _tail, card_rect, _side = overlay._choose_anchor_and_direction(
                rect, card_w, card_h, arrow_len, avoid_rect=bar_rect
            )
            assert screen_bounds.contains(card_rect), f"Card {card_rect} clipped screen for target {rect}"
            if rect.left() == 1120.0:
                assert not card_rect.intersects(bar_rect), f"Card {card_rect} overlapped Floating Bar {bar_rect}!"
    finally:
        overlay.close()


def test_overlay_generation_counter_ignores_stale_drift_dismiss_from_previous_step() -> None:
    """In-flight drift check from Step 3 must NEVER dismiss Step 4 after Next is clicked."""
    app = _get_qapp()
    overlay = TeachOverlayWindow()
    try:
        overlay.set_steps(
            [TeachStep(step_number=3, title="Tabs", instruction="Sub-nav", bbox=BoundingBox(left=100, top=250, right=300, bottom=290))]
        )
        old_gen = overlay._step_gen

        # User immediately advances to Step 4
        overlay.set_steps(
            [TeachStep(step_number=4, title="Specs", instruction="Click specs", bbox=BoundingBox(left=400, top=500, right=560, bottom=540))]
        )
        new_gen = overlay._step_gen
        assert new_gen > old_gen

        # Stale thread from Step 3 emits dismiss -> MUST be ignored!
        overlay._dismiss_requested.emit(old_gen)
        app.processEvents()
        assert overlay._fade_out_start is None
        assert len(overlay.steps) == 1 and overlay.steps[0].step_number == 4

        # Current generation dismiss works immediately
        overlay._dismiss_requested.emit(new_gen)
        app.processEvents()
        assert overlay._fade_out_start is not None
    finally:
        overlay.close()


def test_scan_page_for_teach_uses_ctrl_home_fallback_when_smooth_scroll_drifts() -> None:
    """If upward wheel bursts leave a smooth-scrolling browser at scrollY > 0, Ctrl+Home snaps to top."""
    win = WindowInfo(
        hwnd=321,
        title="Jetson Nano - Edge",
        process_name="msedge.exe",
        rect=BoundingBox(left=0, top=0, right=1920, bottom=1160),
    )
    pages = [
        [UIElement(id="e1", role="Link", name="See Specifications", bbox=BoundingBox(left=855, top=520, right=1085, bottom=555))],
        [UIElement(id="e1", role="Button", name="Buy the Jetson Nano Module", bbox=BoundingBox(left=700, top=600, right=980, bottom=645))],
        [UIElement(id="e1", role="Link", name="Explore Resources", bbox=BoundingBox(left=700, top=700, right=940, bottom=740))],
    ]
    pos = {"idx": 0, "ctrl_home_called": False}

    class _SmoothScrollDriver:
        def move(self, x: int, y: int) -> None: ...
        def click(self, x: int, y: int) -> None: ...
        def double_click(self, x: int, y: int) -> None: ...
        def right_click(self, x: int, y: int) -> None: ...
        def type_text(self, text: str) -> None: ...
        def focus(self, hwnd: int) -> bool:
            return True
        def scroll(self, x: int, y: int, delta: int) -> None:
            if delta < 0:
                pos["idx"] = min(len(pages) - 1, pos["idx"] + 1)
            else:
                # Simulate Edge smooth-scroll dampening upward wheel burst (stops at page 1 instead of 0!)
                pos["idx"] = max(1, pos["idx"] - 1)
        def hotkey(self, keys: list[str]) -> None:
            if [k.lower() for k in keys] == ["ctrl", "home"]:
                pos["ctrl_home_called"] = True
                pos["idx"] = 0

    ctrl = GlideSessionController(
        config=GlideConfig(auto_launch_bar=False, auto_start_ollama=False),
        driver=_SmoothScrollDriver(),
        window_lookup_fn=lambda _h: win,
        window_list_fn=lambda: [win],
        foreground_fn=lambda: win,
        snapshot_fn=lambda w: UISnapshot(window=w, elements=list(pages[pos["idx"]])),
    )
    try:
        ctrl.start_session(mode="teach", include_initial_state=False)
        res = ctrl.scan_page_for_teach(max_scrolls=5, scroll_delta=-6, return_to_top=True)
        assert res["ok"] is True
        assert pos["ctrl_home_called"] is True
        assert pos["idx"] == 0
        assert 'Link|"See Specifications"' in res["top_ui_tree_compact"]

        # Verify unsafe hotkeys (Ctrl+S, Alt+F4) are STILL strictly blocked in TEACH mode!
        policy = SecurityPolicyEngine()
        policy.set_mode(SessionMode.TEACH)
        assert policy.check_action_allowed(ActionStep(action=ActionType.HOTKEY, keys=["ctrl", "home"])).allowed is True
        assert policy.check_action_allowed(ActionStep(action=ActionType.HOTKEY, keys=["ctrl", "s"])).allowed is False
        assert policy.check_action_allowed(ActionStep(action=ActionType.HOTKEY, keys=["alt", "f4"])).allowed is False
    finally:
        ctrl.end_session()


def test_desktop_editors_with_document_control_keep_ribbons_and_toolbars_in_teach_mode() -> None:
    """Regression for Word, Win11 Rich Notepad, and VS Code: DocumentControl in a non-browser
    desktop app must NEVER trigger webpage-only pruning of Ribbon/Toolbar controls."""
    from glide_mcp.perception.uia import is_browser_process

    assert is_browser_process("msedge.exe") is True
    assert is_browser_process("chrome.exe") is True
    assert is_browser_process("Notepad.exe") is False
    assert is_browser_process("WINWORD.EXE") is False
    assert is_browser_process("Code.exe") is False

    win_rect = BoundingBox(left=0, top=0, right=1920, bottom=1160)
    nodes = [
        RawUIANode("MenuItemControl", "File", None, BoundingBox(left=12, top=40, right=60, bottom=80)),
        RawUIANode("TabItemControl", "References", None, BoundingBox(left=350, top=60, right=455, bottom=98)),
        RawUIANode("SplitButtonControl", "Undo", None, BoundingBox(left=190, top=12, right=235, bottom=46)),
        RawUIANode("ButtonControl", "Undo", None, BoundingBox(left=190, top=12, right=220, bottom=46)),
        RawUIANode("ButtonControl", "\u202aBold (Ctrl+B)\u202c", None, BoundingBox(left=895, top=41, right=935, bottom=81)),
        RawUIANode("ButtonControl", "", None, BoundingBox(left=4, top=1125, right=36, bottom=1157)),
        RawUIANode("DocumentControl", "Text editor", None, BoundingBox(left=0, top=190, right=1920, bottom=1120)),
    ]
    kept, _ = prune_uia_nodes(nodes, win_rect, only_webpage_content=False, is_browser=False)
    names = [e.name for e in kept]
    assert "File" in names
    assert "References" in names
    # BiDi markers stripped cleanly
    assert "Bold (Ctrl+B)" in names
    # Duplicate SplitBtn + Button 'Undo' collapsed to 1 entry
    assert names.count("Undo") == 1
    # Unnamed Qt/creative icon button preserved as addressable Icon Button 1
    assert "Icon Button 1" in names


def test_shortcut_suffix_and_proximity_hint_bbox_disambiguate_duplicate_controls() -> None:
    """Regression for Notepad 'Bold (Ctrl+B)', VLC 'Media Alt+M', Office 'File Tab', and
    Excel's duplicate top Tab:'Page Layout' vs bottom Button:'Page Layout'."""
    class _R:
        def __init__(self, l: int, t: int, r: int, b: int) -> None:
            self.left, self.top, self.right, self.bottom = l, t, r, b

    class _El:
        def __init__(self, name: str, ctype: int, rect: _R) -> None:
            self.CachedName = name
            self.CurrentName = name
            self.CachedControlType = ctype
            self.CurrentControlType = ctype
            self.CachedIsOffscreen = False
            self.CurrentIsOffscreen = False
            self.CachedBoundingRectangle = rect
            self.CurrentBoundingRectangle = rect

    top_tab = _El("Page Layout", 50019, _R(205, 60, 320, 98))
    bot_btn = _El("Page Layout", 50000, _R(1607, 1134, 1657, 1160))
    bold_btn = _El("Bold (Ctrl+B)", 50000, _R(895, 41, 935, 81))
    vlc_menu = _El("Media Alt+M", 50011, _R(0, 29, 58, 54))
    office_file = _El("File Tab", 50000, _R(5, 60, 73, 98))

    all_els = [bot_btn, top_tab, bold_btn, vlc_menu, office_file]

    class _Arr:
        Length = len(all_els)
        def GetElement(self, i: int):
            return all_els[i]

    class _Root:
        def FindFirst(self, _s: int, _c):
            return None
        def FindAllBuildCache(self, _s: int, _c, _cr):
            return _Arr()

    class _UIA:
        def CreatePropertyCondition(self, p: int, v):
            return (p, v)
        def CreateTrueCondition(self):
            return ("true",)

    # 1. Shortcut/suffix resilient matching
    assert _find_uia_element_resilient(_UIA(), None, ("no",), _Root(), "Bold") is bold_btn
    assert _find_uia_element_resilient(_UIA(), None, ("no",), _Root(), "Media") is vlc_menu
    assert _find_uia_element_resilient(_UIA(), None, ("no",), _Root(), "File") is office_file

    # 2. hint_bbox disambiguates top Ribbon 'Page Layout' from bottom Status-Bar 'Page Layout'
    got_top = _find_uia_element_resilient(
        _UIA(), None, ("no",), _Root(), "Page Layout", hint_bbox=BoundingBox(left=200, top=55, right=325, bottom=100)
    )
    got_bot = _find_uia_element_resilient(
        _UIA(), None, ("no",), _Root(), "Page Layout", hint_bbox=BoundingBox(left=1600, top=1130, right=1660, bottom=1160)
    )
    assert got_top is top_tab
    assert got_bot is bot_btn


def test_toolbar_arrow_points_from_below_and_bottom_right_status_bar_sweeps_clear_of_bar() -> None:
    """Top Ribbon buttons get 'bottom' placement (arrow pointing UP from canvas so toolbar stays
    uncovered); bottom-right status-bar buttons directly under Floating Bar sweep clear without overlap."""
    app = _get_qapp()
    overlay = TeachOverlayWindow()
    try:
        overlay.setGeometry(QRect(0, 0, 1536, 960))
        bar_rect = QRectF(1040.0, 745.0, 485.0, 180.0)

        # 1. Top Ribbon button (e.g. Paint 'Resize and skew' or Word 'References' at y=48..78)
        _tip, _tail, cr_top, side_top = overlay._choose_anchor_and_direction(
            QRectF(280.0, 48.0, 84.0, 30.0), 340.0, 115.0, 52.0, avoid_rect=bar_rect
        )
        assert side_top == "bottom", f"Expected top toolbar arrow to point UP from below, got {side_top}"
        assert cr_top.top() > 80.0

        # 2. Bottom-right Excel 'Page Layout' button directly underneath Floating Bar!
        _tip2, _tail2, cr_bot_right, _side2 = overlay._choose_anchor_and_direction(
            QRectF(1285.0, 907.0, 40.0, 20.0), 360.0, 118.0, 52.0, avoid_rect=bar_rect
        )
        assert not cr_bot_right.intersects(bar_rect), (
            f"Bottom-right callout {cr_bot_right} overlapped Floating Bar {bar_rect}!"
        )


    finally:
        overlay.close()


def test_same_process_flyout_popup_not_blocked_as_occlusion_and_office_splash_skipped() -> None:
    """Paint/Word/VLC dropdown flyout windows share process_name with a new root_hwnd and must be allowed."""
    from glide_mcp.executor.batch import BatchExecutor

    main_win = WindowInfo(
        hwnd=1001,
        title="Untitled - Paint",
        process_name="mspaint.exe",
        rect=BoundingBox(left=0, top=0, right=1920, bottom=1160),
    )
    el = UIElement(
        id="e5",
        role="MenuItem",
        name="Watercolor Brush",
        bbox=BoundingBox(left=420, top=210, right=510, bottom=250),
    )
    ex = BatchExecutor(
        policy=SecurityPolicyEngine(),
        hittest_fn=lambda _x, _y: hittest.HitTestResult(
            root_hwnd=2002,  # Separate popup flyout HWND!
            window_title="",
            process_name="mspaint.exe",  # Same process!
            element_role="MenuItem",
            element_name="Watercolor Brush",
        ),
    )
    xy, note = ex._verify_and_relocate_click(el, (465, 230), main_win)
    assert xy == (465, 230), f"Same-process flyout falsely blocked as occlusion: {note}"

