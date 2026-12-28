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
import sys
from dataclasses import dataclass

from glide_mcp.models import BoundingBox, WindowInfo
from glide_mcp.perception.uia import _UIA_CTYPE_TO_NAME, ROLE_SHORT_NAMES, _get_thread_uia_client
from glide_mcp.perception.windows import get_window_info
from glide_mcp.security import SecurityPolicyEngine

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _GA_ROOT = 2
else:
    _user32 = None
    _GA_ROOT = 2


@dataclass
class HitTestResult:
    """What is actually sitting at pixel (x, y) right now."""

    root_hwnd: int = 0
    window_title: str = ""
    process_name: str = ""
    element_role: str = ""
    element_name: str = ""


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
            el_name = " ".join((uia_el.CurrentName or "").split())
    except Exception:
        pass

    return HitTestResult(
        root_hwnd=int(root_hwnd or 0),
        window_title=win_title,
        process_name=proc_name,
        element_role=el_role,
        element_name=el_name,
    )


def relocate_element_in_window(
    hwnd: int,
    expected_name: str,
    expected_role: str | None = None,
    hard_timeout_s: float = 0.45,
) -> BoundingBox | None:
    """Find an element by exact name anywhere inside `hwnd` via native C++ UIA FindFirst (~15-40ms).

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
            uia, _cr, _cond = _get_thread_uia_client()
            root = uia.ElementFromHandle(int(hwnd))
            if root is None:
                return
            # UIA_NamePropertyId = 30005, TreeScope_Descendants = 4
            name_cond = uia.CreatePropertyCondition(30005, expected_name)
            found = root.FindFirst(4, name_cond)
            if found is None:
                return
            rect = found.CurrentBoundingRectangle
            if rect.right <= rect.left or rect.bottom <= rect.top:
                return
            if expected_role:
                ctype_id = int(found.CurrentControlType)
                ctype_name = _UIA_CTYPE_TO_NAME.get(ctype_id, "")
                short_role = ROLE_SHORT_NAMES.get(ctype_name, ctype_name.replace("Control", ""))
                if short_role and short_role.lower() != expected_role.lower():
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


def scroll_element_into_view_and_locate(
    hwnd: int,
    expected_name: str,
    hard_timeout_s: float = 0.55,
) -> BoundingBox | None:
    """Find `expected_name` inside `hwnd`, call native UIA ScrollItemPattern.ScrollIntoView()
    so the page scrolls back to that element, and return its fresh on-screen BoundingBox."""
    if not IS_WINDOWS or not hwnd or not expected_name:
        return None
    import threading
    import time

    result_box: list[BoundingBox | None] = []
    done_evt = threading.Event()

    def _worker() -> None:
        try:
            import comtypes.client

            uia, _cr, _cond = _get_thread_uia_client()
            root = uia.ElementFromHandle(int(hwnd))
            if root is None:
                return
            name_cond = uia.CreatePropertyCondition(30005, expected_name)
            found = root.FindFirst(4, name_cond)
            if found is None:
                return
            # UIA_ScrollItemPatternId = 10017
            try:
                mod = comtypes.client.GetModule("UIAutomationCore.dll")
                pat = found.GetCurrentPattern(10017)
                if pat is not None:
                    scroll_item = pat.QueryInterface(mod.IUIAutomationScrollItemPattern)
                    scroll_item.ScrollIntoView()
                    time.sleep(0.08)  # let browser repaint after scroll
            except Exception:
                pass
            rect = found.CurrentBoundingRectangle
            if rect.right > rect.left and rect.bottom > rect.top:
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
    if done_evt.wait(timeout=max(0.2, hard_timeout_s)) and result_box:
        return result_box[0]
    return None


def is_element_match(expected_name: str, actual_name: str) -> bool:
    """Fuzzy match between expected UIA element name and live ElementFromPoint name."""
    exp = " ".join((expected_name or "").strip().lower().split())
    act = " ".join((actual_name or "").strip().lower().split())
    if not exp:
        return True
    if not act:
        # Some nested icon/text children inside a Button carry empty Name; don't false-positive
        return True
    return exp == act or exp in act or act in exp
