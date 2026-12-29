"""Ultra-fast CPU-only Windows UI Automation (UIA) via native IUIAutomationCacheRequest.

Uses Windows' native C++ `FindAllBuildCache` to fetch ALL interactive controls
across deep trees (Chrome, Electron, VS Code, Office, WinUI) in a SINGLE COM call
(~15-65ms) instead of hundreds of slow Python cross-process COM round-trips.
"""

from __future__ import annotations

import contextlib
import re
import sys
import threading
import time
from dataclasses import dataclass

from glide_mcp.models import BoundingBox, UIElement, UISnapshot, WindowInfo
from glide_mcp.perception.web_reader import normalize_browser_url
from glide_mcp.security import redact_secrets

# Strip FontAwesome / Material / NerdFont Private Use Area icon glyphs & zero-width markers
_ICON_GLYPH_RE = re.compile(r"[\ue000-\uf8ff\U000f0000-\U0010ffff\u200b-\u200f\ufeff]")


def strip_icon_glyphs(text: str | None) -> str:
    """Remove invisible/icon-font Private Use Area glyphs (e.g. \\uf105, \\uf05a) and normalize spaces."""
    if not text:
        return ""
    return " ".join(_ICON_GLYPH_RE.sub(" ", text).split())

# Windows UIA ControlType IDs (from UIAutomationClient.h)
_UIA_CTYPE_TO_NAME: dict[int, str] = {
    50000: "ButtonControl",
    50002: "CheckBoxControl",
    50003: "ComboBoxControl",
    50004: "EditControl",
    50005: "HyperlinkControl",
    50007: "ListItemControl",
    50010: "MenuBarControl",
    50011: "MenuItemControl",
    50013: "RadioButtonControl",
    50015: "SliderControl",
    50016: "SpinnerControl",
    50017: "StatusBarControl",
    50019: "TabItemControl",
    50020: "TextControl",
    50024: "TreeItemControl",
    50029: "DataItemControl",
    50030: "DocumentControl",
    50031: "SplitButtonControl",
    50035: "HeaderItemControl",
}

INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "ButtonControl",
        "CheckBoxControl",
        "ComboBoxControl",
        "EditControl",
        "HyperlinkControl",
        "ListItemControl",
        "MenuItemControl",
        "RadioButtonControl",
        "SliderControl",
        "SpinnerControl",
        "SplitButtonControl",
        "TabItemControl",
        "TreeItemControl",
        "DataItemControl",
        "DocumentControl",
        "MenuBarControl",
    }
)

INFORMATIVE_ROLES: frozenset[str] = frozenset(
    {
        "TextControl",
        "HeaderItemControl",
        "StatusBarControl",
    }
)

ROLE_SHORT_NAMES: dict[str, str] = {
    "ButtonControl": "Button",
    "CheckBoxControl": "Checkbox",
    "ComboBoxControl": "ComboBox",
    "EditControl": "Input",
    "HyperlinkControl": "Link",
    "ListItemControl": "ListItem",
    "MenuItemControl": "MenuItem",
    "RadioButtonControl": "Radio",
    "SliderControl": "Slider",
    "SpinnerControl": "Spinner",
    "SplitButtonControl": "SplitBtn",
    "TabItemControl": "Tab",
    "TreeItemControl": "TreeItem",
    "DataItemControl": "Cell",
    "DocumentControl": "Document",
    "MenuBarControl": "MenuBar",
    "TextControl": "Text",
    "HeaderItemControl": "Header",
    "StatusBarControl": "Status",
}

_tls = threading.local()


@dataclass
class RawUIANode:
    control_type: str
    name: str
    value: str | None
    bbox: BoundingBox
    enabled: bool = True
    is_offscreen: bool = False
    is_selected: bool = False


def extract_page_url_from_nodes(raw_nodes: list[RawUIANode]) -> str | None:
    """Extract the active webpage URL from browser address-bar EditControl nodes."""
    for node in raw_nodes:
        if node.control_type == "EditControl" and node.value:
            low_name = (node.name or "").lower()
            if any(k in low_name for k in ("address", "url", "search or enter", "location")):
                norm = normalize_browser_url(node.value)
                if norm:
                    return norm
    # Fallback: any EditControl whose value looks like an http(s) URL
    for node in raw_nodes:
        if node.control_type == "EditControl" and node.value:
            if node.value.strip().lower().startswith(("http://", "https://")):
                norm = normalize_browser_url(node.value)
                if norm:
                    return norm
    return None


def prune_uia_nodes(
    raw_nodes: list[RawUIANode],
    window_rect: BoundingBox,
    max_elements: int = 80,
    only_webpage_content: bool = False,
) -> tuple[list[UIElement], int]:
    """Filter, clip, deduplicate, and compact raw UIA nodes into short-ID UIElements.

    In browsers (Chrome, Edge, Opera), prioritizes interactive controls inside the
    webpage `DocumentControl` viewport ahead of noisy browser tab-strip / toolbar chrome
    so 15-30 open tabs never crowd out webpage forms and buttons.
    """
    # Detect primary webpage Document viewport (if this is a browser window)
    doc_rect: BoundingBox | None = None
    best_doc_area = 0
    for node in raw_nodes:
        if node.control_type == "DocumentControl" and not node.is_offscreen:
            area = node.bbox.width * node.bbox.height
            if area > best_doc_area and area >= 40_000:
                best_doc_area = area
                doc_rect = node.bbox

    candidates: list[tuple[int, int, RawUIANode, str, str, str | None]] = []
    seen_keys: set[tuple[str, str, int, int]] = set()
    pruned = 0
    promoted_selected = 0
    max_promoted_selected = 3

    for node in raw_nodes:
        if node.is_offscreen:
            pruned += 1
            continue

        if node.bbox.width < 4 or node.bbox.height < 4:
            pruned += 1
            continue

        cx, cy = node.bbox.center
        if not window_rect.contains_point(cx, cy):
            pruned += 1
            continue

        is_interactive = node.control_type in INTERACTIVE_ROLES
        is_informative = node.control_type in INFORMATIVE_ROLES

        if not is_interactive and not is_informative:
            pruned += 1
            continue

        clean_name = redact_secrets(strip_icon_glyphs(node.name)) or ""
        clean_val = redact_secrets(strip_icon_glyphs(node.value)) if node.value else None

        if not is_interactive and not clean_name and not clean_val:
            pruned += 1
            continue

        if not clean_name and not clean_val and node.control_type not in (
            "EditControl",
            "DocumentControl",
            "SliderControl",
        ):
            pruned += 1
            continue

        short_role = ROLE_SHORT_NAMES.get(node.control_type, node.control_type.replace("Control", ""))

        # Drop redundant Text labels sitting inside the browser tab strip above the webpage
        if doc_rect is not None and short_role == "Text" and cy < doc_rect.top:
            pruned += 1
            continue

        dedup_key = (short_role, clean_name.lower(), cx // 6, cy // 6)
        if dedup_key in seen_keys:
            pruned += 1
            continue
        seen_keys.add(dedup_key)

        # Priority tiers when a browser Document viewport exists:
        # 0 = interactive controls inside the webpage (forms, buttons, links, inputs)
        # 1 = informative text inside the webpage or browser address bar (Input above doc)
        # 2 = browser tab strip & toolbar buttons (kept only if budget remains)
        # In Teach Mode on a browser, strictly exclude browser chrome/extensions/tab-strip
        # outside the webpage Document viewport so the agent ONLY teaches the website itself!
        if doc_rect is not None:
            in_doc = doc_rect.contains_point(cx, cy) and node.control_type != "DocumentControl"
            if only_webpage_content and not in_doc:
                pruned += 1
                continue
            if in_doc and is_interactive:
                priority = 0
            elif in_doc or (short_role == "Input" and cy < doc_rect.top):
                priority = 1
            else:
                priority = 2
        else:
            priority = 0 if is_interactive else 1

        # Promote at most 3 [selected] items ONLY within their existing priority tier so:
        # - Browser webpage controls ALWAYS stay above browser tabs/chrome
        # - Ctrl+A / 32-cell Excel selections NEVER crowd out buttons or forms
        sel_subprio = 1
        if node.is_selected and promoted_selected < max_promoted_selected:
            sel_subprio = 0
            promoted_selected += 1

        candidates.append((priority, sel_subprio, node, short_role, clean_name, clean_val))

    # Stable sort preserves DOM reading order within each (priority, sel_subprio) bucket
    candidates.sort(key=lambda item: (item[0], item[1]))

    kept: list[UIElement] = []
    for _prio, _sel_sub, node, short_role, clean_name, clean_val in candidates:
        if len(kept) >= max_elements:
            pruned += 1
            continue
        kept.append(
            UIElement(
                id=f"e{len(kept) + 1}",
                role=short_role,
                name=clean_name,
                value=clean_val,
                bbox=node.bbox,
                enabled=node.enabled,
                is_selected=node.is_selected,
                source="uia",
            )
        )

    return kept, pruned


def _get_thread_uia_client():
    """Return a cached per-thread native IUIAutomation COM client + CacheRequest."""
    client = getattr(_tls, "uia", None)
    if client is not None:
        return client, _tls.cache_req, _tls.cond

    import comtypes
    import comtypes.client

    try:
        comtypes.CoInitialize()
    except Exception:
        pass

    with contextlib.redirect_stdout(sys.stderr):
        mod = comtypes.client.GetModule("UIAutomationCore.dll")
        uia = comtypes.client.CreateObject(
            "{ff48dba4-60ef-4201-aa87-54103eef594e}",
            interface=mod.IUIAutomation,
        )

    # Batch-cache ControlType(30003), Name(30005), BoundingRectangle(30001),
    # IsEnabled(30010), IsOffscreen(30022), Value.Value(30045), SelectionItem.IsSelected(30079)
    cr = uia.CreateCacheRequest()
    for pid in (30003, 30005, 30001, 30010, 30022, 30045, 30079):
        cr.AddProperty(pid)

    # Filter out offscreen elements inside Windows C++ before returning to Python
    not_offscreen = uia.CreatePropertyCondition(30022, False)
    _tls.uia = uia
    _tls.cache_req = cr
    _tls.cond = not_offscreen
    return uia, cr, not_offscreen


# Remember windows whose UIA COM tree hung (>hard_timeout) for 30s so we never re-hang
_SLOW_UIA_LOCK = threading.Lock()
_SLOW_UIA_CACHE: dict[tuple[int, str], float] = {}
_SLOW_UIA_TTL_SECONDS = 30.0

_FILE_DIALOG_TITLES: frozenset[str] = frozenset(
    {"save as", "open", "save", "browse", "select folder", "choose file"}
)


def _is_slow_uia_cached(hwnd: int, title: str) -> bool:
    key = (hwnd, title)
    now = time.monotonic()
    with _SLOW_UIA_LOCK:
        exp = _SLOW_UIA_CACHE.get(key)
        if exp is None:
            return False
        if now >= exp:
            _SLOW_UIA_CACHE.pop(key, None)
            return False
        return True


def _mark_slow_uia(hwnd: int, title: str, ttl: float = _SLOW_UIA_TTL_SECONDS) -> None:
    with _SLOW_UIA_LOCK:
        if len(_SLOW_UIA_CACHE) >= 128:
            _SLOW_UIA_CACHE.clear()
        _SLOW_UIA_CACHE[(hwnd, title)] = time.monotonic() + ttl


def _extract_uia_raw_sync(
    hwnd: int,
    title: str,
    max_elements: int,
    max_ms: float,
) -> list[RawUIANode]:
    """Run native COM UIA extraction on the current worker thread."""
    t0 = time.perf_counter()
    raw_nodes: list[RawUIANode] = []
    try:
        uia, cr, cond = _get_thread_uia_client()
        root = uia.ElementFromHandle(hwnd)
        if root is None:
            return raw_nodes

        # File dialogs (Save As / Open) embed a huge File Explorer/OneDrive tree that can
        # hang TreeScope_Descendants for 2+ minutes — use fast TreeScope_Children (2) instead!
        low_title = (title or "").strip().lower()
        scope = 2 if low_title in _FILE_DIALOG_TITLES else 4  # 2=Children, 4=Descendants
        arr = root.FindAllBuildCache(scope, cond, cr)
        total = arr.Length if arr else 0
        deadline = t0 + (max_ms / 1000.0)
        cap = min(total, max_elements * 6)

        for i in range(cap):
            # Even if FindAllBuildCache itself took >max_ms (e.g. heavy Excel/Word),
            # still inspect at least `max_elements` items instead of returning 0!
            if i >= max_elements and i % 32 == 0 and time.perf_counter() > deadline:
                break
            try:
                item = arr.GetElement(i)
                ctype_id = int(item.CachedControlType)
                ctype_name = _UIA_CTYPE_TO_NAME.get(ctype_id)
                if ctype_name is None:
                    continue
                rect = item.CachedBoundingRectangle
                if rect.right <= rect.left or rect.bottom <= rect.top:
                    continue

                val: str | None = None
                # Skip DocumentControl (50030) Value so Word/Chrome never copy megabytes of text!
                if ctype_id in (50004, 50003):
                    try:
                        raw_v = item.GetCachedPropertyValue(30045)
                        if isinstance(raw_v, str) and raw_v:
                            val = raw_v[:120]
                    except Exception:
                        val = None

                # Strictly require Python `bool` True for SelectionItem.IsSelected (30079) so
                # Windows' NotSupported COM sentinel object NEVER evaluates truthy!
                is_sel = False
                if ctype_id in (50007, 50019, 50024, 50029):  # ListItem, Tab, TreeItem, DataItem
                    try:
                        raw_sel = item.GetCachedPropertyValue(30079)
                        if isinstance(raw_sel, bool) and raw_sel is True:
                            is_sel = True
                    except Exception:
                        is_sel = False

                raw_nodes.append(
                    RawUIANode(
                        control_type=ctype_name,
                        name=item.CachedName or "",
                        value=val,
                        bbox=BoundingBox(
                            left=int(rect.left),
                            top=int(rect.top),
                            right=int(rect.right),
                            bottom=int(rect.bottom),
                        ),
                        enabled=bool(item.CachedIsEnabled),
                        is_offscreen=bool(item.CachedIsOffscreen),
                        is_selected=is_sel,
                    )
                )
            except Exception:
                continue
    except Exception:
        pass
    return raw_nodes


def extract_uia_snapshot(
    window: WindowInfo,
    max_depth: int = 8,
    max_elements: int = 60,
    max_ms: float = 180.0,
    hard_timeout_s: float = 0.45,
    only_webpage_content: bool = False,
) -> UISnapshot:
    """Capture a pruned UIA snapshot with a hard wall-clock timeout (~450ms max).

    Prevents hung Windows COM calls (e.g. Excel's virtual grid or Save As OneDrive trees)
    from ever stalling a batch for 60-135+ seconds.
    """
    t0 = time.perf_counter()
    raw_nodes: list[RawUIANode] = []

    if sys.platform == "win32" and window.hwnd:
        if not _is_slow_uia_cached(window.hwnd, window.title):
            result_box: list[list[RawUIANode]] = []
            done_evt = threading.Event()

            def _worker() -> None:
                try:
                    result_box.append(
                        _extract_uia_raw_sync(window.hwnd, window.title, max_elements, max_ms)
                    )
                finally:
                    done_evt.set()

            t = threading.Thread(target=_worker, daemon=True)
            t.start()
            if done_evt.wait(timeout=max(0.15, hard_timeout_s)):
                if result_box:
                    raw_nodes = result_box[0]
            else:
                # Hard timeout hit — remember this slow window for 30s so we never re-hang!
                _mark_slow_uia(window.hwnd, window.title)

    page_url = extract_page_url_from_nodes(raw_nodes)
    kept, pruned = prune_uia_nodes(
        raw_nodes,
        window.rect,
        max_elements=max_elements,
        only_webpage_content=only_webpage_content,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    return UISnapshot(
        window=window,
        elements=kept,
        page_url=page_url,
        perception_source="uia",
        capture_ms=round(elapsed_ms, 2),
        total_raw_nodes=len(raw_nodes),
        pruned_nodes=pruned,
        timestamp=time.time(),
    )
