"""Real-time Pre-Click Hit-Testing & Auto-Relocation on Windows (<5ms, zero APIs).

Prevents misclicks when:
1. A Windows notification toast or popup slides over the target (x, y) -> Occlusion detected
   via Win32 `WindowFromPoint` + `GetAncestor(GA_ROOT)` (<0.2ms).
2. A banner/toolbar shifts a button to new coordinates -> Layout shift detected via native
   `IUIAutomation.ElementFromPoint` (~2-5ms) and auto-relocated via `FindFirst` (~15-40ms).
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import re
import sys
from dataclasses import dataclass

from glide_mcp.models import BoundingBox, WindowInfo
from glide_mcp.perception.uia import (
    _UIA_CTYPE_TO_NAME,
    INTERACTIVE_ROLES,
    ROLE_SHORT_NAMES,
    _get_thread_uia_client,
    _humanize_automation_id,
    is_browser_process,
    strip_icon_glyphs,
)

# Trailing keyboard shortcut / Office tab suffix patterns: "Bold (Ctrl+B)", "Media Alt+M", "File Tab"
_SHORTCUT_SUFFIX_RE = re.compile(
    r"\s*(?:\((?:ctrl|alt|shift|win|cmd|f\d+)[^)]*\)|\balt\+[a-z0-9]\b|\bctrl\+[a-z0-9+]+|\btab$)\s*$",
    re.IGNORECASE,
)
from glide_mcp.perception.windows import get_window_info
from glide_mcp.security import SecurityPolicyEngine

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _GA_ROOT = 2
    _MOUSEEVENTF_WHEEL = 0x0800
    _WHEEL_DELTA = 120
else:
    _user32 = None
    _GA_ROOT = 2
    _MOUSEEVENTF_WHEEL = 0x0800
    _WHEEL_DELTA = 120


@dataclass
class HitTestResult:
    """What is actually sitting at pixel (x, y) right now."""

    root_hwnd: int = 0
    window_title: str = ""
    process_name: str = ""
    element_role: str = ""
    element_name: str = ""


def _norm_label(text: str | None) -> str:
    """Lowercase, icon-glyph-stripped, whitespace-collapsed label for resilient UIA matching."""
    return strip_icon_glyphs(text).lower()


def _base_label(norm_text: str) -> str:
    """Strip trailing shortcut hints like '(ctrl+b)', 'alt+m', or ' tab' for exact tool matching."""
    return _SHORTCUT_SUFFIX_RE.sub("", norm_text).strip()


def hit_test_point(x: int, y: int, policy: SecurityPolicyEngine | None = None) -> HitTestResult:
    """Inspect the exact window and UIA control currently under pixel (x, y) in ~2-5ms."""
    if not IS_WINDOWS:
        return HitTestResult()

    pt = wt.POINT(int(x), int(y))
    child_hwnd = _user32.WindowFromPoint(pt)
    root_hwnd = _user32.GetAncestor(child_hwnd, _GA_ROOT) if child_hwnd else 0
    if not root_hwnd:
        root_hwnd = child_hwnd

    win_title = ""
    proc_name = ""
    if root_hwnd:
        w = get_window_info(int(root_hwnd), policy=policy)
        if w is not None:
            win_title = w.title
            proc_name = w.process_name

    el_role = ""
    el_name = ""
    try:
        uia, _cr, _cond = _get_thread_uia_client()
        uia_el = uia.ElementFromPoint(pt)
        if uia_el is not None:
            ctype_id = int(uia_el.CurrentControlType)
            ctype_name = _UIA_CTYPE_TO_NAME.get(ctype_id, "")
            el_role = ROLE_SHORT_NAMES.get(ctype_name, ctype_name.replace("Control", ""))
            el_name = strip_icon_glyphs(uia_el.CurrentName)
    except Exception:
        pass

    return HitTestResult(
        root_hwnd=int(root_hwnd or 0),
        window_title=win_title,
        process_name=proc_name,
        element_role=el_role,
        element_name=el_name,
    )


def _role_matches(ctype_id: int, expected_role: str | None) -> bool:
    if not expected_role:
        return True
    ctype_name = _UIA_CTYPE_TO_NAME.get(ctype_id, "")
    short_role = ROLE_SHORT_NAMES.get(ctype_name, ctype_name.replace("Control", ""))
    return not short_role or short_role.lower() == expected_role.lower()


def _find_uia_element_resilient(
    uia,
    cache_req,
    not_offscreen_cond,
    root,
    expected_name: str,
    expected_role: str | None = None,
    allow_offscreen: bool = False,
    hint_bbox: BoundingBox | None = None,
):
    """Locate a UIA element inside `root` by exact Name first (when unambiguous), then
    glyph-stripped / shortcut-tolerant / proximity-disambiguated `FindAllBuildCache` fallback."""
    # 1. Fast native C++ exact Name lookup ONLY when no disambiguating hint_bbox is needed
    if hint_bbox is None:
        try:
            name_cond = uia.CreatePropertyCondition(30005, expected_name)
            found = root.FindFirst(4, name_cond)
            if found is not None:
                if _role_matches(int(found.CurrentControlType), expected_role):
                    if allow_offscreen:
                        return found
                    r = found.CurrentBoundingRectangle
                    if r.right > r.left and r.bottom > r.top and not bool(found.CurrentIsOffscreen):
                        return found
        except Exception:
            pass

    # 2. Resilient glyph-stripped / shortcut-tolerant / HelpText+AutomationId / hint_bbox fallback
    norm_exp = _norm_label(expected_name)
    if not norm_exp:
        return None
    base_exp = _base_label(norm_exp) or norm_exp
    hint_cx, hint_cy = hint_bbox.center if hint_bbox is not None else (0, 0)

    cond = uia.CreateTrueCondition() if allow_offscreen else not_offscreen_cond
    arr = root.FindAllBuildCache(4, cond, cache_req)
    if not arr:
        return None

    count = min(int(arr.Length), 1600)
    best_el = None
    best_score: tuple[int, int, int, int, int] | None = None

    for idx in range(count):
        try:
            el = arr.GetElement(idx)
            ctype_id = int(el.CachedControlType)
            if not _role_matches(ctype_id, expected_role):
                continue

            raw_name = el.CachedName or ""
            if not raw_name.strip() and hasattr(el, "GetCachedPropertyValue"):
                try:
                    ht_v = el.GetCachedPropertyValue(30013)
                    aid_v = el.GetCachedPropertyValue(30011)
                    raw_name = _humanize_automation_id(
                        aid_v if isinstance(aid_v, str) else None,
                        ht_v if isinstance(ht_v, str) else None,
                    )
                except Exception:
                    raw_name = ""
            if not raw_name:
                continue
            norm_cand = _norm_label(raw_name)
            if not norm_cand:
                continue
            base_cand = _base_label(norm_cand) or norm_cand

            if norm_cand == norm_exp:
                match_tier = 0
            elif base_cand == base_exp:
                # e.g. 'Bold' == 'Bold (Ctrl+B)', 'Media' == 'Media Alt+M', 'File' == 'File Tab'
                match_tier = 1
            elif len(norm_exp) >= 3 and norm_exp in norm_cand:
                match_tier = 2
            elif len(norm_cand) >= 5 and norm_cand in norm_exp:
                match_tier = 3
            else:
                continue

            ctype_name = _UIA_CTYPE_TO_NAME.get(ctype_id, "")
            is_inter = 0 if ctype_name in INTERACTIVE_ROLES and ctype_name != "DocumentControl" else 1
            is_off = 1 if bool(el.CachedIsOffscreen) else 0
            r = el.CachedBoundingRectangle
            if not allow_offscreen:
                if is_off or r.right <= r.left or r.bottom <= r.top:
                    continue
            len_diff = abs(len(base_cand) - len(base_exp))
            if hint_bbox is not None and r.right > r.left and r.bottom > r.top:
                rcx = int(r.left + r.right) // 2
                rcy = int(r.top + r.bottom) // 2
                prox_dist = abs(rcx - hint_cx) + abs(rcy - hint_cy)
            else:
                prox_dist = 0
            score = (match_tier, is_inter, is_off, len_diff, prox_dist)
            if best_score is None or score < best_score:
                best_score = score
                best_el = el
                if hint_bbox is None and score == (0, 0, 0, 0, 0):
                    break
        except Exception:
            continue

    return best_el


def relocate_element_in_window(
    hwnd: int,
    expected_name: str,
    expected_role: str | None = None,
    hard_timeout_s: float = 0.45,
    hint_bbox: BoundingBox | None = None,
) -> BoundingBox | None:
    """Find an element by exact or glyph-stripped name anywhere inside `hwnd` (~15-45ms).

    Not limited to the top-80 snapshot budget, and guarded by a hard wall-clock timeout so
    it can never stall on huge virtual grids or OneDrive trees.
    """
    if not IS_WINDOWS or not hwnd or not expected_name:
        return None
    import threading

    result_box: list[BoundingBox | None] = []
    done_evt = threading.Event()

    def _worker() -> None:
        try:
            uia, cr, cond = _get_thread_uia_client()
            root = uia.ElementFromHandle(int(hwnd))
            if root is None:
                return
            found = _find_uia_element_resilient(
                uia,
                cr,
                cond,
                root,
                expected_name,
                expected_role=expected_role,
                allow_offscreen=False,
                hint_bbox=hint_bbox,
            )
            if found is None:
                return
            rect = found.CurrentBoundingRectangle
            if rect.right <= rect.left or rect.bottom <= rect.top:
                return
            result_box.append(
                BoundingBox(
                    left=int(rect.left),
                    top=int(rect.top),
                    right=int(rect.right),
                    bottom=int(rect.bottom),
                )
            )
        except Exception:
            pass
        finally:
            done_evt.set()

    threading.Thread(target=_worker, daemon=True).start()
    if done_evt.wait(timeout=max(0.15, hard_timeout_s)) and result_box:
        return result_box[0]
    return None


def _get_viewport_bounds(
    uia, root, hwnd: int, is_browser: bool = True
) -> tuple[int, int, int, int]:
    """Return `(left, top, right, bottom)` of the scrollable DocumentControl (ONLY in browsers)
    or the full application window (in desktop apps like Word, Notepad, Paint, Excel, VLC)."""
    if is_browser:
        try:
            # UIA_ControlTypePropertyId = 30003, DocumentControl = 50030
            doc_cond = uia.CreatePropertyCondition(30003, 50030)
            doc = root.FindFirst(4, doc_cond)
            if doc is not None:
                dr = doc.CurrentBoundingRectangle
                if (dr.right - dr.left) >= 240 and (dr.bottom - dr.top) >= 160:
                    return int(dr.left), int(dr.top), int(dr.right), int(dr.bottom)
        except Exception:
            pass
    try:
        wr = root.CurrentBoundingRectangle
        if wr.right > wr.left and wr.bottom > wr.top:
            return int(wr.left), int(wr.top), int(wr.right), int(wr.bottom)
    except Exception:
        pass
    if IS_WINDOWS and _user32 is not None:
        r = wt.RECT()
        if _user32.GetWindowRect(int(hwnd), ctypes.byref(r)):
            return int(r.left), int(r.top), int(r.right), int(r.bottom)
    return 0, 0, 1920, 1080


def _is_occluded_by_sticky_chrome(uia, target_rect, expected_name: str, vp_width: int) -> bool:
    """Use live `ElementFromPoint` at the target center to detect if a sticky navbar/banner covers it."""
    try:
        cx = int((target_rect.left + target_rect.right) // 2)
        cy = int((target_rect.top + target_rect.bottom) // 2)
        hit = uia.ElementFromPoint(wt.POINT(cx, cy))
        if hit is None:
            return False
        hit_name = _norm_label(hit.CurrentName)
        exp_norm = _norm_label(expected_name)
        if hit_name and exp_norm:
            if hit_name == exp_norm or exp_norm in hit_name or (len(hit_name) >= 4 and hit_name in exp_norm):
                return False
        hr = hit.CurrentBoundingRectangle
        tw = max(1, int(target_rect.right - target_rect.left))
        hw = max(1, int(hr.right - hr.left))
        # If ElementFromPoint hits a completely different named button/link OR a wide sticky bar
        if hit_name and exp_norm and hit_name != exp_norm:
            if abs(int(hr.top) - int(target_rect.top)) > 24 or hw > max(tw * 2.5, vp_width * 0.55):
                return True
            # Different sibling nav link right at the same y-band (e.g. sticky "Hardware" over "See Specifications")
            return True
        if hw > max(tw * 3.0, vp_width * 0.65) and int(hr.bottom - hr.top) <= 180:
            return True
    except Exception:
        pass
    return False


def _wait_for_scroll_and_settle(
    el,
    before_top: int,
    start_timeout_s: float = 0.62,
    settle_polls: int = 4,
    interval_s: float = 0.045,
):
    """Two-phase smooth-scroll waiter for Chromium/Edge UIA:
    1. Wait up to `start_timeout_s` for UIA `CurrentBoundingRectangle.top` to move by >8px away
       from `before_top` (on `scroll-behavior: smooth` pages across 3000px, Chromium holds the
       pre-scroll UIA rect for ~450-520ms and commits the new rect all at once when scroll ends;
       on instant-scroll pages, it commits in ~45-90ms and exits Phase 1 immediately!).
    2. Once real movement (>8px) is seen, wait until two consecutive polls stabilize within <=2px.
    """
    import time

    t0 = time.monotonic()
    cur = el.CurrentBoundingRectangle
    moved = abs(int(cur.top) - int(before_top)) > 8
    while not moved and (time.monotonic() - t0) < start_timeout_s:
        time.sleep(interval_s)
        cur = el.CurrentBoundingRectangle
        if abs(int(cur.top) - int(before_top)) > 8:
            moved = True
            break

    if not moved:
        return cur

    prev = cur
    stable_hits = 0
    for _ in range(settle_polls + 3):
        time.sleep(interval_s)
        cur = el.CurrentBoundingRectangle
        if abs(int(cur.top) - int(prev.top)) <= 2 and abs(int(cur.left) - int(prev.left)) <= 2:
            stable_hits += 1
            if stable_hits >= 2:
                return cur
        else:
            stable_hits = 0
        prev = cur
    return cur


def _nudge_wheel_at(cx: int, cy: int, wheel_ticks: int) -> None:
    """Send a synthetic mouse-wheel scroll nudge at `(cx, cy)` using Win32 SendInput."""
    if not IS_WINDOWS or _user32 is None or wheel_ticks == 0:
        return
    import time
    from glide_mcp.executor.actions import Win32InputDriver

    try:
        orig = wt.POINT()
        has_orig = bool(_user32.GetCursorPos(ctypes.byref(orig)))
        _user32.SetCursorPos(int(cx), int(cy))
        time.sleep(0.006)
        Win32InputDriver(smooth_mouse=False).scroll(int(cx), int(cy), int(wheel_ticks))
        time.sleep(0.008)
        if has_orig:
            _user32.SetCursorPos(int(orig.x), int(orig.y))
    except Exception:
        pass


def scroll_element_into_view_and_locate(
    hwnd: int,
    expected_name: str,
    expected_role: str | None = None,
    hard_timeout_s: float = 2.8,
    hint_bbox: BoundingBox | None = None,
) -> BoundingBox | None:
    """Find `expected_name` inside `hwnd` (even with FontAwesome icon glyphs), scroll it cleanly
    into the unobstructed middle of the viewport (clearing sticky headers/footers!), wait for
    smooth-scroll stabilization, and return its exact on-screen BoundingBox."""
    if not IS_WINDOWS or not hwnd or not expected_name:
        return None
    import threading
    import time

    from glide_mcp.perception.windows import focus_window

    result_box: list[BoundingBox | None] = []
    done_evt = threading.Event()

    def _worker() -> None:
        try:
            import comtypes.client

            uia, cr, cond = _get_thread_uia_client()
            root = uia.ElementFromHandle(int(hwnd))
            if root is None:
                return
            found = _find_uia_element_resilient(
                uia,
                cr,
                cond,
                root,
                expected_name,
                expected_role=expected_role,
                allow_offscreen=True,
                hint_bbox=hint_bbox,
            )
            if found is None:
                return

            win_meta = get_window_info(int(hwnd))
            # Default to browser=True only if window metadata is unavailable (e.g. unit test fake hwnd)
            # or when the real process is a web browser (msedge/chrome/firefox/brave/opera).
            is_browser = True if win_meta is None else is_browser_process(win_meta.process_name)

            vp_left, vp_top, vp_right, vp_bottom = _get_viewport_bounds(
                uia, root, int(hwnd), is_browser=is_browser
            )
            vp_w = max(200, vp_right - vp_left)
            vp_h = max(200, vp_bottom - vp_top)
            vp_cx = (vp_left + vp_right) // 2
            vp_cy = (vp_top + vp_bottom) // 2

            rect = found.CurrentBoundingRectangle
            is_off = bool(found.CurrentIsOffscreen)
            has_rect = rect.right > rect.left and rect.bottom > rect.top

            # Desktop apps (Word, Excel, PowerPoint, Paint, Rich Notepad, VS Code, VLC):
            # Ribbon, Menu, Toolbar, and StatusBar controls live near the top/bottom edges of the
            # window by design — never mistake them for CSS sticky web headers or scroll them away!
            if not is_browser:
                if (
                    not is_off
                    and has_rect
                    and int(rect.bottom) > vp_top + 2
                    and int(rect.top) < vp_bottom - 2
                ):
                    result_box.append(
                        BoundingBox(
                            left=int(rect.left),
                            top=int(rect.top),
                            right=int(rect.right),
                            bottom=int(rect.bottom),
                        )
                    )
                    return

            sticky_clear_top = vp_top + (min(215, int(vp_h * 0.24)) if is_browser else 24)
            sticky_clear_bot = vp_bottom - (min(85, int(vp_h * 0.10)) if is_browser else 24)
            ideal_mid_y = (sticky_clear_top + sticky_clear_bot) // 2

            in_vp = (
                not is_off
                and has_rect
                and int(rect.top) >= vp_top + 6
                and int(rect.bottom) <= vp_bottom - 10
            )

            # Fast path: already comfortably visible in the viewport AND not covered by a sticky bar!
            if in_vp and not _is_occluded_by_sticky_chrome(uia, rect, expected_name, vp_w):
                if int(rect.top) >= sticky_clear_top or not _is_occluded_by_sticky_chrome(
                    uia, rect, expected_name, vp_w
                ):
                    result_box.append(
                        BoundingBox(
                            left=int(rect.left),
                            top=int(rect.top),
                            right=int(rect.right),
                            bottom=int(rect.bottom),
                        )
                    )
                    return

            # Ensure target window is visible at (vp_cx, vp_cy) before scrolling
            if IS_WINDOWS and _user32 is not None:
                pt_chk = wt.POINT(int(vp_cx), int(vp_cy))
                ch = _user32.WindowFromPoint(pt_chk)
                top_h = _user32.GetAncestor(ch, _GA_ROOT) if ch else 0
                if int(top_h or 0) != int(hwnd):
                    focus_window(int(hwnd))
                    time.sleep(0.04)

            # 1. Try native UIA ScrollItemPattern (10017) first
            try:
                mod = comtypes.client.GetModule("UIAutomationCore.dll")
                pat = found.GetCurrentPattern(10017)
                if pat:
                    before_scroll_top = int(rect.top)
                    scroll_item = pat.QueryInterface(mod.IUIAutomationScrollItemPattern)
                    scroll_item.ScrollIntoView()
                    rect = _wait_for_scroll_and_settle(
                        found, before_top=before_scroll_top, start_timeout_s=0.65
                    )
            except Exception:
                pass

            # 2. Closed-loop proportional wheel centering & sticky-header clearance:
            # Handles BOTH Chromium ScrollIntoView jamming elements under sticky headers AND
            # smooth-scrolling/custom containers where ScrollIntoView leaves element off-screen!
            for _ in range(4):
                rect = found.CurrentBoundingRectangle
                if rect.right <= rect.left or rect.bottom <= rect.top:
                    break
                r_top = int(rect.top)
                r_bot = int(rect.bottom)
                r_cy = (r_top + r_bot) // 2

                too_high = r_top < sticky_clear_top or (
                    r_top >= vp_top and _is_occluded_by_sticky_chrome(uia, rect, expected_name, vp_w)
                )
                too_low = r_bot > sticky_clear_bot and r_top > sticky_clear_top + 60

                if not too_high and not too_low:
                    break

                if too_high:
                    dist_px = max(140, ideal_mid_y - r_cy)
                    ticks = max(3, min(12, dist_px // 95))
                else:
                    dist_px = max(140, r_cy - ideal_mid_y)
                    ticks = -max(3, min(12, dist_px // 95))

                old_top = r_top
                _nudge_wheel_at(vp_cx, vp_cy, wheel_ticks=ticks)
                rect = _wait_for_scroll_and_settle(
                    found, before_top=old_top, start_timeout_s=0.55
                )
                if abs(int(rect.top) - old_top) <= 4:
                    # Element is fixed/sticky itself or page reached hard scroll boundary
                    break

            rect = found.CurrentBoundingRectangle
            # Never return an off-viewport rect (prevents arrows pointing at taskbar or tab strip!)
            if (
                rect.right > rect.left
                and rect.bottom > rect.top
                and int(rect.bottom) > vp_top + 8
                and int(rect.top) < vp_bottom - 8
            ):
                result_box.append(
                    BoundingBox(
                        left=int(rect.left),
                        top=int(rect.top),
                        right=int(rect.right),
                        bottom=int(rect.bottom),
                    )
                )
        except Exception:
            pass
        finally:
            done_evt.set()

    threading.Thread(target=_worker, daemon=True).start()
    if done_evt.wait(timeout=max(0.25, hard_timeout_s)) and result_box:
        return result_box[0]
    return None


def is_element_match(expected_name: str, actual_name: str) -> bool:
    """Fuzzy match between expected UIA element name and live ElementFromPoint name."""
    exp = _norm_label(expected_name)
    act = _norm_label(actual_name)
    if not exp:
        return True
    if not act:
        # Some nested icon/text children inside a Button carry empty Name; don't false-positive
        return True
    return exp == act or exp in act or act in exp
