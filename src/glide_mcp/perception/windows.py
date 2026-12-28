"""Win32 window enumeration and metadata via ctypes (zero admin privileges required)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import os
import sys

from glide_mcp.models import BoundingBox, WindowInfo
from glide_mcp.security import SecurityPolicyEngine

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    _PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    # Enable Per-Monitor V2 DPI Awareness so GetWindowRect, UIA, mss, and SendInput
    # all share exact physical pixel coordinates on 125%/150% scaled Windows laptops.
    try:
        _user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except Exception:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                _user32.SetProcessDPIAware()
            except Exception:
                pass
else:
    _user32 = None
    _kernel32 = None


_PID_PROC_CACHE: dict[int, str] = {}


def _get_process_name(pid: int) -> str:
    if not IS_WINDOWS or pid <= 0:
        return "unknown.exe"
    cached = _PID_PROC_CACHE.get(pid)
    if cached is not None:
        return cached
    handle = _kernel32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return "unknown.exe"
    try:
        buf_size = wt.DWORD(512)
        buf = ctypes.create_unicode_buffer(buf_size.value)
        if _kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(buf_size)):
            name = os.path.basename(buf.value)
            if len(_PID_PROC_CACHE) >= 256:
                _PID_PROC_CACHE.clear()
            _PID_PROC_CACHE[pid] = name
            return name
        return "unknown.exe"
    finally:
        _kernel32.CloseHandle(handle)


def get_window_info(hwnd: int, policy: SecurityPolicyEngine | None = None) -> WindowInfo | None:
    """Fetch metadata and bounding box for a specific window handle."""
    if not IS_WINDOWS or not hwnd or not _user32.IsWindow(hwnd):
        return None

    length = _user32.GetWindowTextLengthW(hwnd)
    buf = ctypes.create_unicode_buffer(length + 1)
    _user32.GetWindowTextW(hwnd, buf, length + 1)
    title = buf.value.strip()

    rect = wt.RECT()
    if not _user32.GetWindowRect(hwnd, ctypes.byref(rect)):
        return None

    pid = wt.DWORD(0)
    _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    proc_name = _get_process_name(pid.value)

    is_visible = bool(_user32.IsWindowVisible(hwnd))
    is_minimized = bool(_user32.IsIconic(hwnd))

    info = WindowInfo(
        hwnd=int(hwnd),
        title=title or proc_name,
        process_name=proc_name,
        pid=int(pid.value),
        rect=BoundingBox(
            left=int(rect.left),
            top=int(rect.top),
            right=int(rect.right),
            bottom=int(rect.bottom),
        ),
        is_visible=is_visible,
        is_minimized=is_minimized,
    )

    if policy is not None:
        decision = policy.check_window_sensitivity(info)
        info.is_blocked = not decision.allowed
        info.block_reason = None if decision.allowed else decision.reason

    return info


def list_visible_windows(
    policy: SecurityPolicyEngine | None = None,
    include_blocked: bool = False,
    exclude_title_prefixes: tuple[str, ...] = (
        "glideX Floating Bar",
        "glideX Teach Overlay",
        "Glide MCP",
        "Recording toolbar",
    ),
) -> list[WindowInfo]:
    """Enumerate top-level visible windows (titles/processes only — no content inspection)."""
    if not IS_WINDOWS:
        return []

    results: list[WindowInfo] = []

    def _callback(hwnd: int, _lparam: int) -> bool:
        if not _user32.IsWindowVisible(hwnd):
            return True
        length = _user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        info = get_window_info(hwnd, policy=policy)
        if info is None:
            return True
        if info.rect.width < 50 or info.rect.height < 50:
            return True
        if any(info.title.startswith(p) for p in exclude_title_prefixes):
            return True
        if info.is_blocked and not include_blocked:
            return True
        results.append(info)
        return True

    enum_cb = _WNDENUMPROC(_callback)
    _user32.EnumWindows(enum_cb, 0)
    return results


def get_foreground_window(policy: SecurityPolicyEngine | None = None) -> WindowInfo | None:
    """Return metadata for whichever window is currently active/focused on screen."""
    if not IS_WINDOWS:
        return None
    hwnd = _user32.GetForegroundWindow()
    if not hwnd:
        return None
    return get_window_info(int(hwnd), policy=policy)


def get_virtual_screen_rect() -> BoundingBox:
    """Return the full virtual desktop bounding box across all monitors."""
    if not IS_WINDOWS:
        return BoundingBox(left=0, top=0, right=1920, bottom=1080)
    vx = int(_user32.GetSystemMetrics(76))
    vy = int(_user32.GetSystemMetrics(77))
    vw = max(1, int(_user32.GetSystemMetrics(78)))
    vh = max(1, int(_user32.GetSystemMetrics(79)))
    return BoundingBox(left=vx, top=vy, right=vx + vw, bottom=vy + vh)


def get_cursor_position() -> tuple[int, int]:
    """Return current OS mouse cursor coordinates."""
    if not IS_WINDOWS:
        return (100, 100)
    pt = wt.POINT()
    _user32.GetCursorPos(ctypes.byref(pt))
    return (int(pt.x), int(pt.y))


def focus_window(hwnd: int) -> bool:
    """Reliably bring any target window to foreground on Windows (bypasses Foreground Lock)."""
    if not IS_WINDOWS or not hwnd or not _user32.IsWindow(hwnd):
        return False
    if _user32.IsIconic(hwnd):
        _user32.ShowWindow(hwnd, 9)  # SW_RESTORE
    else:
        _user32.ShowWindow(hwnd, 5)  # SW_SHOW

    # Standard Win32 AttachThreadInput + Alt-key tap lets a background MCP server
    # reliably bring an existing window (e.g. Edge/Chrome) to the foreground on the 1st try
    fg_hwnd = _user32.GetForegroundWindow()
    if fg_hwnd == hwnd:
        return True

    cur_tid = _kernel32.GetCurrentThreadId()
    fg_tid = _user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
    target_tid = _user32.GetWindowThreadProcessId(hwnd, None)

    attached_fg = False
    attached_target = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(_user32.AttachThreadInput(cur_tid, fg_tid, True))
        if target_tid and target_tid != cur_tid and target_tid != fg_tid:
            attached_target = bool(_user32.AttachThreadInput(cur_tid, target_tid, True))

        # Tap VK_MENU (Alt) via keybd_event to unlock SetForegroundWindow cleanly
        _user32.keybd_event(0x12, 0, 0x0001, 0)
        _user32.keybd_event(0x12, 0, 0x0001 | 0x0002, 0)
        _user32.BringWindowToTop(hwnd)
        ok = bool(_user32.SetForegroundWindow(hwnd))
        return ok
    finally:
        if attached_target:
            _user32.AttachThreadInput(cur_tid, target_tid, False)
        if attached_fg:
            _user32.AttachThreadInput(cur_tid, fg_tid, False)
