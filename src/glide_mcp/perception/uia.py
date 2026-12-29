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

# Strip FontAwesome / Material / NerdFont Private Use Area icon glyphs, zero-width & BiDi markers
_ICON_GLYPH_RE = re.compile(
    r"[\ue000-\uf8ff\U000f0000-\U0010ffff\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]"
)
_CAMEL_SPLIT_RE = re.compile(r"(?<=[a-z])(?=[A-Z])|[_-]+")
_BORING_AID_RE = re.compile(
    r"^(?:qt_|m_|btn\d*$|button\d*$|control\d*$|item\d*$|PART_|[0-9a-fA-F-]{6,}$)",
    re.IGNORECASE,
)

BROWSER_PROCESSES: frozenset[str] = frozenset(
    {
        "msedge.exe",
        "chrome.exe",
        "firefox.exe",
        "brave.exe",
        "opera.exe",
        "vivaldi.exe",
        "arc.exe",
        "waterfox.exe",
        "thorium.exe",
        "floorp.exe",
        "iexplore.exe",
    }
)


def is_browser_process(process_name: str | None) -> bool:
    """Return True ONLY for web browsers (never Word, Notepad, VS Code, or OneNote)."""
    if not process_name:
        return False
    return process_name.strip().lower() in BROWSER_PROCESSES


def strip_icon_glyphs(text: str | None) -> str:
    """Remove invisible/icon-font Private Use Area glyphs, BiDi isolates, and normalize spaces."""
    if not text:
        return ""
    return " ".join(_ICON_GLYPH_RE.sub(" ", text).split())


def _humanize_automation_id(aid: str | None, help_text: str | None) -> str:
    """Synthesize a clean human fallback label when an icon button has an empty UIA Name."""
    if help_text:
        first_line = strip_icon_glyphs(help_text.splitlines()[0])
        if 2 <= len(first_line) <= 64:
            return first_line
    if aid:
        raw = aid.strip()
        if 2 <= len(raw) <= 48 and not _BORING_AID_RE.search(raw) and any(c.isalpha() for c in raw):
            cleaned = re.sub(r"(?:Button|Control|Switch|Toggle|Item)$", "", raw)
            words = " ".join(_CAMEL_SPLIT_RE.sub(" ", cleaned or raw).split())
            if len(words) >= 2:
                return words
    return ""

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
    is_browser: bool | None = None,
) -> tuple[list[UIElement], int]:
    """Filter, clip, deduplicate, and compact raw UIA nodes into short-ID UIElements.

    In browsers (Chrome, Edge, Opera), prioritizes interactive controls inside the
    webpage `DocumentControl` viewport ahead of noisy browser tab-strip / toolbar chrome.
    In desktop editors (Word, Rich Notepad, VS Code, OneNote), `DocumentControl` is the
    editing canvas — their Ribbon/Toolbar controls outside `DocumentControl` are NEVER stripped!
    """
    # Detect primary webpage Document viewport ONLY when the window is a web browser
    # (or legacy unit test calls prune_uia_nodes directly with only_webpage_content=True and is_browser=None)
    treat_doc_as_webpage = True if is_browser is True else (False if is_browser is False else True)
    doc_rect: BoundingBox | None = None
    best_doc_area = 0
    if treat_doc_as_webpage:
        for node in raw_nodes:
            if node.control_type == "DocumentControl" and not node.is_offscreen:
                area = node.bbox.width * node.bbox.height
                if area > best_doc_area and area >= 40_000:
                    best_doc_area = area
                    doc_rect = node.bbox

    candidates: list[tuple[int, int, RawUIANode, str, str, str | None]] = []
    seen_keys: set[tuple[str, str, int, int]] = set()
    seen_btn_labels: set[tuple[str, int, int]] = set()
    named_btn_count = sum(
        1
        for n in raw_nodes
        if not n.is_offscreen
        and n.control_type in ("ButtonControl", "SplitButtonControl")
        and bool(strip_icon_glyphs(n.name))
    )
    rescue_unnamed_icons = (is_browser is False) and (named_btn_count < 5)
    unnamed_icon_buttons = 0
    max_unnamed_icon_buttons = 6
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
            # Rescue unnamed icon-only toolbar buttons in Qt5/legacy creative apps (e.g. VLC playback bar)
            # when the app exposes almost no named ButtonControls (<5 named buttons).
            if (
                rescue_unnamed_icons
                and node.control_type in ("ButtonControl", "CheckBoxControl")
                and 12 <= node.bbox.width <= 80
                and 12 <= node.bbox.height <= 80
                and unnamed_icon_buttons < max_unnamed_icon_buttons
            ):
                unnamed_icon_buttons += 1
                clean_name = f"Icon Button {unnamed_icon_buttons}"
            else:
                pruned += 1
                continue

        short_role = ROLE_SHORT_NAMES.get(node.control_type, node.control_type.replace("Control", ""))

        # Drop redundant Text labels sitting inside the browser tab strip above the webpage
        if doc_rect is not None and short_role == "Text" and cy < doc_rect.top:
            pruned += 1
            continue

        # Collapse duplicate Office Ribbon SplitButton + child Button pairs with identical label & region
        if short_role in ("Button", "SplitBtn") and clean_name:
            btn_region_key = (clean_name.lower(), cx // 24, cy // 24)
            if btn_region_key in seen_btn_labels:
                pruned += 1
                continue
            seen_btn_labels.add(btn_region_key)

        dedup_key = (short_role, clean_name.lower(), cx // 6, cy // 6)
        if dedup_key in seen_keys:
            pruned += 1
            continue
        seen_keys.add(dedup_key)

        # Priority tiers when a browser Document viewport exists:
        if doc_rect is not None:
            in_doc = doc_rect.contains_point(cx, cy) and node.control_type != "DocumentControl"
            if only_webpage_content and treat_doc_as_webpage and not in_doc:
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
    # IsEnabled(30010), AutomationId(30011), HelpText(30013), IsOffscreen(30022),
    # Value.Value(30045), SelectionItem.IsSelected(30079)
    cr = uia.CreateCacheRequest()
    for pid in (30003, 30005, 30001, 30010, 30011, 30013, 30022, 30045, 30079):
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
        # Give a dedicated 120ms local-memory unpack budget AFTER FindAllBuildCache returns so
        # Office Ribbons (Excel/Word/PowerPoint) never truncate 75% of already-cached buttons!
        post_cache_deadline = time.perf_counter() + max(0.12, max_ms / 1000.0)
        cap = min(total, max_elements * 10)

        for i in range(cap):
            if i >= max_elements * 3 and i % 64 == 0 and time.perf_counter() > post_cache_deadline:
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

                raw_name = item.CachedName or ""
                if not raw_name.strip() and ctype_id in (50000, 50002, 50011, 50019, 50031):
                    try:
                        ht_val = item.GetCachedPropertyValue(30013)
                        aid_val = item.GetCachedPropertyValue(30011)
                        raw_name = _humanize_automation_id(
                            aid_val if isinstance(aid_val, str) else None,
                            ht_val if isinstance(ht_val, str) else None,
                        )
                    except Exception:
                        raw_name = ""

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
                        name=raw_name,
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
    hard_timeout_s: float = 0.70,
    only_webpage_content: bool = False,
) -> UISnapshot:
    """Capture a pruned UIA snapshot with a hard wall-clock timeout (~700ms max).

    Allows Electron apps (VS Code, Obsidian, Figma) ~500-600ms for their one-time lazy
    accessibility wakeup without falsely blacklisting them, while still preventing hung
    COM trees (e.g. 66s Excel virtual grid or 135s Save As OneDrive trees) from ever stalling.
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

    is_browser = is_browser_process(window.process_name)
    page_url = extract_page_url_from_nodes(raw_nodes) if is_browser else None
    kept, pruned = prune_uia_nodes(
        raw_nodes,
        window.rect,
        max_elements=max_elements,
        only_webpage_content=(only_webpage_content and is_browser),
        is_browser=is_browser,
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
