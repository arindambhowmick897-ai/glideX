"""Perception pruning, CPU pixel-diff, speculative batching, and pre-click hit-test tests."""

from __future__ import annotations

import sys
import time

import pytest
from PIL import Image, ImageDraw

from glide_mcp.config import GlideConfig
from glide_mcp.executor.batch import BatchExecutor
from glide_mcp.models import (
    ActionStep,
    ActionType,
    BoundingBox,
    CheckpointType,
    SessionMode,
    UIElement,
    UISnapshot,
    WindowInfo,
)
from glide_mcp.perception.hittest import HitTestResult, hit_test_point
from glide_mcp.perception.screen import capture_window_region, compute_frame_diff
from glide_mcp.perception.uia import RawUIANode, prune_uia_nodes
from glide_mcp.security import SecurityPolicyEngine


class MockDriver:
    def __init__(self) -> None:
        self.events: list[tuple] = []

    def move(self, x: int, y: int) -> None:
        self.events.append(("move", x, y))

    def click(self, x: int, y: int) -> None:
        self.events.append(("click", x, y))

    def double_click(self, x: int, y: int) -> None:
        self.events.append(("double_click", x, y))

    def right_click(self, x: int, y: int) -> None:
        self.events.append(("right_click", x, y))

    def type_text(self, text: str) -> None:
        self.events.append(("type_text", text))

    def hotkey(self, keys: list[str]) -> None:
        self.events.append(("hotkey", tuple(keys)))

    def scroll(self, x: int, y: int, delta: int) -> None:
        self.events.append(("scroll", x, y, delta))

    def focus(self, hwnd: int) -> bool:
        self.events.append(("focus", hwnd))
        return True


def _sample_window() -> WindowInfo:
    return WindowInfo(
        hwnd=2026,
        title="Editor - MockApp",
        process_name="mockapp.exe",
        pid=1234,
        rect=BoundingBox(left=100, top=100, right=900, bottom=700),
    )


def _ok_hit(win: WindowInfo):
    return lambda _x, _y: HitTestResult(
        root_hwnd=win.hwnd, window_title=win.title, process_name=win.process_name
    )


def _sample_snapshot(win: WindowInfo, extra_elements: list[UIElement] | None = None) -> UISnapshot:
    els = [
        UIElement(
            id="e1",
            role="Button",
            name="File",
            bbox=BoundingBox(left=120, top=120, right=180, bottom=150),
        ),
        UIElement(
            id="e2",
            role="Input",
            name="Document Title",
            value="Draft",
            bbox=BoundingBox(left=200, top=200, right=500, bottom=235),
        ),
        UIElement(
            id="e3",
            role="Button",
            name="Save",
            bbox=BoundingBox(left=520, top=200, right=600, bottom=235),
        ),
    ]
    if extra_elements:
        els.extend(extra_elements)
    return UISnapshot(window=win, elements=els, perception_source="uia", capture_ms=4.2)


def test_11_uia_pruner_drops_offscreen_tiny_layout_and_out_of_bounds_nodes() -> None:
    win_rect = BoundingBox(left=100, top=100, right=900, bottom=700)
    raw = [
        RawUIANode("ButtonControl", "Export", None, BoundingBox(left=150, top=150, right=230, bottom=180)),
        RawUIANode("PaneControl", "MainContainer", None, BoundingBox(left=100, top=100, right=900, bottom=700)),
        RawUIANode("ButtonControl", "Hidden", None, BoundingBox(left=200, top=200, right=280, bottom=230), is_offscreen=True),
        RawUIANode("ButtonControl", "Tiny", None, BoundingBox(left=200, top=200, right=202, bottom=202)),
        RawUIANode("ButtonControl", "OtherApp", None, BoundingBox(left=1200, top=120, right=1300, bottom=160)),
        RawUIANode("ButtonControl", "", None, BoundingBox(left=300, top=300, right=340, bottom=330)),
        RawUIANode("EditControl", "", "hello", BoundingBox(left=300, top=400, right=600, bottom=430)),
    ]
    kept, pruned = prune_uia_nodes(raw, win_rect, max_elements=50)
    assert len(kept) == 2
    assert pruned == 5
    assert [e.id for e in kept] == ["e1", "e2"]


def test_12_uia_pruner_deduplicates_overlapping_elements_and_caps_max() -> None:
    win_rect = BoundingBox(left=0, top=0, right=1000, bottom=800)
    raw = [
        RawUIANode("ButtonControl", "OK", None, BoundingBox(left=100, top=100, right=160, bottom=130)),
        RawUIANode("ButtonControl", "OK", None, BoundingBox(left=101, top=101, right=161, bottom=131)),
    ] + [
        RawUIANode(
            "ButtonControl",
            f"Item {i}",
            None,
            BoundingBox(left=100 + (i % 10) * 60, top=200 + (i // 10) * 40, right=150 + (i % 10) * 60, bottom=230 + (i // 10) * 40),
        )
        for i in range(30)
    ]
    kept, pruned = prune_uia_nodes(raw, win_rect, max_elements=15)
    assert len(kept) == 15
    assert pruned == len(raw) - 15


def test_13_compact_snapshot_format_and_invalid_capture_box() -> None:
    win = _sample_window()
    snap = _sample_snapshot(win)
    compact = snap.to_compact_text()
    assert 'e1|Button|"File"@(150,135)' in compact
    assert 'e2|Input|"Document Title" val="Draft"@(350,217)' in compact

    with pytest.raises(ValueError):
        capture_window_region(BoundingBox(left=100, top=100, right=100, bottom=200))


def test_14_cpu_frame_diff_identical_vs_changed_images() -> None:
    img1 = Image.new("RGB", (640, 480), color=(30, 30, 34))
    img2 = img1.copy()
    same_score, ms_same = compute_frame_diff(img1, img2)
    assert same_score == 0.0
    assert ms_same < 100.0

    img3 = img1.copy()
    draw = ImageDraw.Draw(img3)
    draw.rectangle([100, 100, 400, 320], fill=(240, 240, 250))
    diff_score, ms_diff = compute_frame_diff(img1, img3)
    assert diff_score > 0.15
    assert ms_diff < 100.0


def test_15_batch_executor_multi_step_success_single_roundtrip() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    win = _sample_window()
    policy.approve_window(win)
    driver = MockDriver()
    snap = _sample_snapshot(win)

    executor = BatchExecutor(
        policy=policy,
        driver=driver,
        snapshot_fn=lambda _w: snap,
        cursor_fn=lambda: (400, 400),
        foreground_fn=lambda: win,
        hittest_fn=_ok_hit(win),
    )

    steps = [
        ActionStep(action=ActionType.MOVE, x=350, y=217, wait_ms=0),
        ActionStep(action=ActionType.FOCUS, wait_ms=0),
        ActionStep(action=ActionType.CLICK, element_id="e2", wait_ms=0),
        ActionStep(action=ActionType.HOTKEY, keys=["ctrl", "a"], wait_ms=0),
        ActionStep(action=ActionType.TYPE_TEXT, text="Final Q4 Report", wait_ms=0),
        ActionStep(action=ActionType.CLICK, element_id="e3", wait_ms=0),
        ActionStep(action=ActionType.SCROLL, element_id="e2", scroll_delta=-3, wait_ms=0),
    ]
    res, post_snap = executor.run_batch(steps, initial_snapshot=snap)
    assert res.success is True
    assert res.steps_executed == 7
    assert post_snap is not None
    assert driver.events == [
        ("move", 350, 217),
        ("focus", 2026),
        ("click", 350, 217),
        ("hotkey", ("ctrl", "a")),
        ("type_text", "Final Q4 Report"),
        ("click", 560, 217),
        ("scroll", 350, 217, -3),
    ]


def test_16_batch_executor_aborts_mid_batch_on_ui_changed_checkpoint_failure() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    win = _sample_window()
    policy.approve_window(win)
    driver = MockDriver()
    snap = _sample_snapshot(win)

    static_img = Image.new("RGB", (800, 600), color=(40, 40, 40))

    executor = BatchExecutor(
        policy=policy,
        driver=driver,
        snapshot_fn=lambda _w: snap,
        capture_fn=lambda _rect: (static_img, 1.5),
        cursor_fn=lambda: (400, 400),
        foreground_fn=lambda: win,
        hittest_fn=_ok_hit(win),
    )

    steps = [
        ActionStep(action=ActionType.CLICK, element_id="e1", wait_ms=0, checkpoint=CheckpointType.UI_CHANGED),
        ActionStep(action=ActionType.CLICK, element_id="e3", wait_ms=0),
    ]
    res, _ = executor.run_batch(steps, initial_snapshot=snap)
    assert res.success is False
    assert res.steps_executed == 1
    assert "UI_CHANGED" in (res.aborted_reason or "")
    assert len(driver.events) == 1


def test_17_batch_executor_element_present_checkpoint_refreshes_dialog() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    win = _sample_window()
    policy.approve_window(win)
    driver = MockDriver()

    snap_before = _sample_snapshot(win)
    snap_after = _sample_snapshot(
        win,
        extra_elements=[
            UIElement(
                id="e4",
                role="Button",
                name="Confirm Export",
                bbox=BoundingBox(left=400, top=400, right=520, bottom=440),
            )
        ],
    )

    executor = BatchExecutor(
        policy=policy,
        driver=driver,
        snapshot_fn=lambda _w: snap_after,
        cursor_fn=lambda: (400, 400),
        foreground_fn=lambda: win,
        hittest_fn=_ok_hit(win),
    )

    steps = [
        ActionStep(
            action=ActionType.CLICK,
            element_id="e1",
            wait_ms=0,
            checkpoint=CheckpointType.ELEMENT_PRESENT,
            checkpoint_value="Confirm Export",
        ),
        ActionStep(action=ActionType.CLICK, element_id="e4", wait_ms=0),
    ]
    res, _ = executor.run_batch(steps, initial_snapshot=snap_before)
    assert res.success is True
    assert res.steps_executed == 2
    assert driver.events[-1] == ("click", 460, 420)


def test_18_batch_executor_stops_on_missing_element_id() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    win = _sample_window()
    policy.approve_window(win)
    driver = MockDriver()
    snap = _sample_snapshot(win)

    executor = BatchExecutor(
        policy=policy,
        driver=driver,
        snapshot_fn=lambda _w: snap,
        cursor_fn=lambda: (400, 400),
        foreground_fn=lambda: win,
        hittest_fn=_ok_hit(win),
    )
    res, _ = executor.run_batch(
        [ActionStep(action=ActionType.CLICK, element_id="e999", wait_ms=0)],
        initial_snapshot=snap,
    )
    assert res.success is False
    assert "e999" in (res.aborted_reason or "")
    assert driver.events == []


def test_19_batch_executor_aborts_mid_batch_when_user_triggers_corner_failsafe() -> None:
    policy = SecurityPolicyEngine(GlideConfig(enable_corner_failsafe=True))
    policy.set_mode(SessionMode.ACT)
    win = _sample_window()
    policy.approve_window(win)
    driver = MockDriver()
    snap = _sample_snapshot(win)

    cursor_positions = iter([(300, 300), (1, 1), (300, 300)])

    executor = BatchExecutor(
        policy=policy,
        driver=driver,
        snapshot_fn=lambda _w: snap,
        cursor_fn=lambda: next(cursor_positions, (1, 1)),
        foreground_fn=lambda: win,
        hittest_fn=_ok_hit(win),
    )
    steps = [
        ActionStep(action=ActionType.CLICK, element_id="e1", wait_ms=0),
        ActionStep(action=ActionType.CLICK, element_id="e2", wait_ms=0),
        ActionStep(action=ActionType.CLICK, element_id="e3", wait_ms=0),
    ]
    res, _ = executor.run_batch(steps, initial_snapshot=snap)
    assert res.success is False
    assert policy.is_killed is True
    assert len(driver.events) == 1


def test_42_preclick_occlusion_by_notification_toast_aborts_safely() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    win = _sample_window()
    driver = MockDriver()
    snap = _sample_snapshot(win)

    toast_hit = lambda _x, _y: HitTestResult(
        root_hwnd=99999,
        window_title="New Notification",
        process_name="ShellExperienceHost.exe",
        element_role="Button",
        element_name="Dismiss",
    )
    executor = BatchExecutor(
        policy=policy,
        driver=driver,
        snapshot_fn=lambda _w: snap,
        cursor_fn=lambda: (400, 400),
        foreground_fn=lambda: win,
        hittest_fn=toast_hit,
    )
    res, _ = executor.run_batch(
        [ActionStep(action=ActionType.CLICK, element_id="e3", wait_ms=0)],
        initial_snapshot=snap,
    )
    assert res.success is False
    assert "occlusion" in (res.aborted_reason or "").lower()
    assert "ShellExperienceHost.exe" in (res.aborted_reason or "")
    assert driver.events == []


def test_43_preclick_layout_shift_auto_relocates_and_clicks_new_position() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    win = _sample_window()
    driver = MockDriver()
    snap = _sample_snapshot(win)

    def _shifted_hit(x: int, y: int) -> HitTestResult:
        if y < 250:
            return HitTestResult(
                root_hwnd=win.hwnd,
                window_title=win.title,
                process_name=win.process_name,
                element_role="Text",
                element_name="Cookie Banner",
            )
        return HitTestResult(
            root_hwnd=win.hwnd,
            window_title=win.title,
            process_name=win.process_name,
            element_role="Button",
            element_name="Save",
        )

    def _relocate(hwnd: int, name: str, role: str | None) -> BoundingBox | None:
        if hwnd == win.hwnd and name == "Save":
            return BoundingBox(left=520, top=270, right=600, bottom=310)
        return None

    executor = BatchExecutor(
        policy=policy,
        driver=driver,
        snapshot_fn=lambda _w: snap,
        cursor_fn=lambda: (400, 400),
        foreground_fn=lambda: win,
        hittest_fn=_shifted_hit,
        relocate_fn=_relocate,
    )
    res, _ = executor.run_batch(
        [ActionStep(action=ActionType.CLICK, element_id="e3", wait_ms=0)],
        initial_snapshot=snap,
    )
    assert res.success is True
    assert driver.events == [("click", 560, 290)]
    assert "Auto-relocated" in res.outcomes[0].detail


def test_44_preclick_layout_shift_unrelocatable_aborts_safely() -> None:
    policy = SecurityPolicyEngine()
    policy.set_mode(SessionMode.ACT)
    win = _sample_window()
    driver = MockDriver()
    snap = _sample_snapshot(win)

    shifted_hit = lambda _x, _y: HitTestResult(
        root_hwnd=win.hwnd,
        window_title=win.title,
        process_name=win.process_name,
        element_role="Button",
        element_name="Cancel",
    )
    executor = BatchExecutor(
        policy=policy,
        driver=driver,
        snapshot_fn=lambda _w: snap,
        cursor_fn=lambda: (400, 400),
        foreground_fn=lambda: win,
        hittest_fn=shifted_hit,
        relocate_fn=lambda _h, _n, _r: None,
    )
    res, _ = executor.run_batch(
        [ActionStep(action=ActionType.CLICK, element_id="e3", wait_ms=0)],
        initial_snapshot=snap,
    )
    assert res.success is False
    assert "layout shift" in (res.aborted_reason or "").lower()
    assert driver.events == []


def test_46_live_win32_hit_test_point_smoke() -> None:
    if sys.platform != "win32":
        return
    t0 = time.perf_counter()
    hit = hit_test_point(500, 500)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert hit.root_hwnd > 0
    assert elapsed_ms < 250.0


def test_64_uia_pruner_prioritizes_webpage_document_over_browser_tabs() -> None:
    win_rect = BoundingBox(left=0, top=0, right=1920, bottom=1160)
    raw: list[RawUIANode] = []
    # 20 open browser tabs (Tab + inner Text each = 40 chrome nodes above Document)
    for i in range(20):
        x = 50 + i * 80
        raw.append(RawUIANode("TabItemControl", f"Tab {i}", None, BoundingBox(left=x, top=10, right=x + 70, bottom=40)))
        raw.append(RawUIANode("TextControl", f"Tab {i}", None, BoundingBox(left=x + 5, top=15, right=x + 65, bottom=35)))
    # Browser address bar
    raw.append(RawUIANode("EditControl", "Address field", "https://github.com/new", BoundingBox(left=200, top=55, right=1400, bottom=85)))
    # Webpage Document viewport (y = 100..1150)
    raw.append(RawUIANode("DocumentControl", "New repository", "https://github.com/new", BoundingBox(left=0, top=100, right=1920, bottom=1150)))
    # Webpage form controls inside Document
    raw.append(RawUIANode("EditControl", "Repository name *", "", BoundingBox(left=850, top=380, right=1300, bottom=420)))
    raw.append(RawUIANode("ButtonControl", "Create repository", None, BoundingBox(left=1200, top=940, right=1380, bottom=980)))

    kept, _pruned = prune_uia_nodes(raw, win_rect, max_elements=10)
    names = [e.name for e in kept]
    assert "Repository name *" in names
    assert "Create repository" in names
    assert "Address field" in names
    # Webpage interactive controls MUST come before tab-bar chrome
    assert names.index("Repository name *") < names.index("Address field")
