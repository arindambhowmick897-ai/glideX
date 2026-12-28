"""Native Windows SendInput low-latency action driver (zero admin rights required)."""

from __future__ import annotations

import ctypes
import re
import sys
import time
from typing import Callable, Protocol

from glide_mcp.perception.windows import focus_window, get_cursor_position

IS_WINDOWS = sys.platform == "win32"

_INLINE_KEY_RE = re.compile(r"\{([a-zA-Z0-9_+]+)\}")

# Virtual-key codes for common hotkey names
VK_MAP: dict[str, int] = {
    "ctrl": 0x11,
    "control": 0x11,
    "alt": 0x12,
    "shift": 0x10,
    "win": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "tab": 0x09,
    "esc": 0x1B,
    "escape": 0x1B,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
    # Win32 letter virtual-key codes are ALWAYS uppercase ASCII (0x41-0x5A), NOT lowercase!
    **{chr(c): ord(chr(c).upper()) for c in range(ord("a"), ord("z") + 1)},
    **{str(d): 0x30 + d for d in range(10)},
}


def parse_type_text_segments(text: str) -> list[tuple[str, str | list[str]]]:
    """Parse text into visible typing segments and inline key/combo tokens.

    - Normalizes ``\\r\\n`` to ``\\n`` (no stray ``\\r``).
    - Maps ``\\t`` -> ``("hotkey", ["tab"])`` and ``\\n`` -> ``("hotkey", ["enter"])``.
    - Maps valid inline tokens like ``{tab}``, ``{enter}``, ``{f2}``, ``{ctrl+b}``,
      ``{alt+f1}`` to real ``("hotkey", [...])`` events.
    - Leaves unrecognized brace expressions (e.g. JSON ``{"a": 1}``) as literal text!
    """
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    segments: list[tuple[str, str | list[str]]] = []

    def _emit_plain(chunk: str) -> None:
        buf: list[str] = []
        for ch in chunk:
            if ch == "\t":
                if buf:
                    segments.append(("text", "".join(buf)))
                    buf.clear()
                segments.append(("hotkey", ["tab"]))
            elif ch == "\n":
                if buf:
                    segments.append(("text", "".join(buf)))
                    buf.clear()
                segments.append(("hotkey", ["enter"]))
            else:
                buf.append(ch)
        if buf:
            segments.append(("text", "".join(buf)))

    pos = 0
    for m in _INLINE_KEY_RE.finditer(normalized):
        raw_expr = m.group(1).strip().lower()
        parts = [p.strip() for p in raw_expr.split("+") if p.strip()]
        # Valid only if every part is a known key in VK_MAP (and single letters only in combos
        # like {ctrl+b}, not bare {a} which could be prose/template text)
        is_valid_token = bool(parts) and all(p in VK_MAP for p in parts) and (
            len(parts) > 1 or len(parts[0]) > 1
        )
        if not is_valid_token:
            continue
        if m.start() > pos:
            _emit_plain(normalized[pos : m.start()])
        segments.append(("hotkey", parts))
        pos = m.end()

    if pos < len(normalized):
        _emit_plain(normalized[pos:])
    return segments


class InputDriver(Protocol):
    """Protocol allowing real Win32 SendInput or deterministic mock driver in tests."""

    def move(self, x: int, y: int) -> None: ...
    def click(self, x: int, y: int) -> None: ...
    def double_click(self, x: int, y: int) -> None: ...
    def right_click(self, x: int, y: int) -> None: ...
    def type_text(self, text: str) -> None: ...
    def hotkey(self, keys: list[str]) -> None: ...
    def scroll(self, x: int, y: int, delta: int) -> None: ...
    def focus(self, hwnd: int) -> bool: ...


if IS_WINDOWS:
    _user32 = ctypes.windll.user32

    _INPUT_MOUSE = 0
    _INPUT_KEYBOARD = 1

    _MOUSEEVENTF_MOVE = 0x0001
    _MOUSEEVENTF_LEFTDOWN = 0x0002
    _MOUSEEVENTF_LEFTUP = 0x0004
    _MOUSEEVENTF_RIGHTDOWN = 0x0008
    _MOUSEEVENTF_RIGHTUP = 0x0010
    _MOUSEEVENTF_WHEEL = 0x0800
    _MOUSEEVENTF_ABSOLUTE = 0x8000
    _MOUSEEVENTF_VIRTUALDESK = 0x4000

    _KEYEVENTF_KEYUP = 0x0002
    _KEYEVENTF_UNICODE = 0x0004

    class _MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", ctypes.c_long),
            ("dy", ctypes.c_long),
            ("mouseData", ctypes.c_ulong),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
        ]

    class _KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", ctypes.c_ushort),
            ("wScan", ctypes.c_ushort),
            ("dwFlags", ctypes.c_ulong),
            ("time", ctypes.c_ulong),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
        ]

    class _HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", ctypes.c_ulong),
            ("wParamL", ctypes.c_ushort),
            ("wParamH", ctypes.c_ushort),
        ]

    class _INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", _MOUSEINPUT), ("ki", _KEYBDINPUT), ("hi", _HARDWAREINPUT)]

    class _INPUT(ctypes.Structure):
        _fields_ = [("type", ctypes.c_ulong), ("union", _INPUT_UNION)]

    _user32.VkKeyScanW.argtypes = [ctypes.c_wchar]
    _user32.VkKeyScanW.restype = ctypes.c_short
    _user32.MapVirtualKeyW.argtypes = [ctypes.c_uint, ctypes.c_uint]
    _user32.MapVirtualKeyW.restype = ctypes.c_uint
    _user32.GetKeyState.argtypes = [ctypes.c_int]
    _user32.GetKeyState.restype = ctypes.c_short

    def _send_inputs(inputs: list[_INPUT]) -> None:
        arr = (_INPUT * len(inputs))(*inputs)
        _user32.SendInput(len(inputs), ctypes.byref(arr), ctypes.sizeof(_INPUT))

    def _to_absolute(x: int, y: int) -> tuple[int, int]:
        vx = _user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
        vy = _user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
        vw = max(1, _user32.GetSystemMetrics(78))  # SM_CXVIRTUALSCREEN
        vh = max(1, _user32.GetSystemMetrics(79))  # SM_CYVIRTUALSCREEN
        ax = int((x - vx) * 65535 / vw)
        ay = int((y - vy) * 65535 / vh)
        return ax, ay


class Win32InputDriver:
    """Fast native Windows SendInput driver with smooth real-time mouse glide."""

    def _move_mouse_instant(self, x: int, y: int) -> None:
        if not IS_WINDOWS:
            return
        ax, ay = _to_absolute(x, y)
        inp = _INPUT(
            type=_INPUT_MOUSE,
            union=_INPUT_UNION(
                mi=_MOUSEINPUT(
                    dx=ax,
                    dy=ay,
                    mouseData=0,
                    dwFlags=_MOUSEEVENTF_MOVE | _MOUSEEVENTF_ABSOLUTE | _MOUSEEVENTF_VIRTUALDESK,
                )
            ),
        )
        _send_inputs([inp])

    def _move_mouse(self, x: int, y: int, glide_steps: int = 1, glide_ms: float = 0.0) -> None:
        """Move cursor to (x, y) on screen — instant (0ms) by default for maximum speed."""
        if not IS_WINDOWS:
            return
        if glide_ms <= 0.0 or glide_steps <= 1:
            self._move_mouse_instant(x, y)
            return
        start_x, start_y = get_cursor_position()
        dx = x - start_x
        dy = y - start_y
        if abs(dx) + abs(dy) < 12:
            self._move_mouse_instant(x, y)
            return
        step_sleep = (glide_ms / 1000.0) / glide_steps
        for i in range(1, glide_steps + 1):
            t = i / glide_steps
            eased = 1.0 - (1.0 - t) ** 3
            cx = int(round(start_x + dx * eased))
            cy = int(round(start_y + dy * eased))
            self._move_mouse_instant(cx, cy)
            time.sleep(step_sleep)

    def move(self, x: int, y: int) -> None:
        self._move_mouse(x, y)

    def click(self, x: int, y: int) -> None:
        if not IS_WINDOWS:
            return
        self._move_mouse(x, y)
        down = _INPUT(type=_INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=_MOUSEEVENTF_LEFTDOWN)))
        up = _INPUT(type=_INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=_MOUSEEVENTF_LEFTUP)))
        _send_inputs([down, up])

    def double_click(self, x: int, y: int) -> None:
        self.click(x, y)
        time.sleep(0.035)
        self.click(x, y)

    def right_click(self, x: int, y: int) -> None:
        if not IS_WINDOWS:
            return
        self._move_mouse(x, y)
        down = _INPUT(type=_INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=_MOUSEEVENTF_RIGHTDOWN)))
        up = _INPUT(type=_INPUT_MOUSE, union=_INPUT_UNION(mi=_MOUSEINPUT(dwFlags=_MOUSEEVENTF_RIGHTUP)))
        _send_inputs([down, up])

    def _send_unicode_char(self, ch: str) -> None:
        if not IS_WINDOWS or not ch:
            return
        # Prefer genuine hardware-equivalent Virtual-Key + ScanCode events via VkKeyScanW
        # for standard ASCII characters (100% immune to Windows 11 WinUI 3 Notepad VK_PACKET glitches!)
        if ord(ch) < 128:
            res = int(_user32.VkKeyScanW(ch))
            if res != -1:
                vk = res & 0xFF
                shift_state = (res >> 8) & 0xFF
                if vk and shift_state in (0, 1):
                    # Respect physical Caps Lock state so Word/Excel/file names never invert case!
                    if ch.isalpha() and bool(_user32.GetKeyState(0x14) & 1):
                        shift_state ^= 1
                    scan = int(_user32.MapVirtualKeyW(vk, 0))
                    shift_scan = int(_user32.MapVirtualKeyW(0x10, 0)) if shift_state == 1 else 0
                    shift_pressed = False
                    try:
                        if shift_state == 1:
                            _send_inputs(
                                [
                                    _INPUT(
                                        type=_INPUT_KEYBOARD,
                                        union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=0x10, wScan=shift_scan)),
                                    )
                                ]
                            )
                            shift_pressed = True
                            time.sleep(0.002)
                        _send_inputs(
                            [
                                _INPUT(
                                    type=_INPUT_KEYBOARD,
                                    union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, wScan=scan)),
                                ),
                                _INPUT(
                                    type=_INPUT_KEYBOARD,
                                    union=_INPUT_UNION(
                                        ki=_KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=_KEYEVENTF_KEYUP)
                                    ),
                                ),
                            ]
                        )
                    finally:
                        if shift_pressed:
                            time.sleep(0.002)
                            _send_inputs(
                                [
                                    _INPUT(
                                        type=_INPUT_KEYBOARD,
                                        union=_INPUT_UNION(
                                            ki=_KEYBDINPUT(
                                                wVk=0x10, wScan=shift_scan, dwFlags=_KEYEVENTF_KEYUP
                                            )
                                        ),
                                    )
                                ]
                            )
                    return

        # Fallback to KEYEVENTF_UNICODE for non-ASCII symbols (₹, —, accented chars, emoji)
        code = ord(ch)
        down = _INPUT(
            type=_INPUT_KEYBOARD,
            union=_INPUT_UNION(ki=_KEYBDINPUT(wScan=code, dwFlags=_KEYEVENTF_UNICODE)),
        )
        up = _INPUT(
            type=_INPUT_KEYBOARD,
            union=_INPUT_UNION(
                ki=_KEYBDINPUT(wScan=code, dwFlags=_KEYEVENTF_UNICODE | _KEYEVENTF_KEYUP)
            ),
        )
        _send_inputs([down, up])

    def type_text(
        self,
        text: str,
        should_abort: Callable[[], bool] | None = None,
        char_delay_s: float = 0.005,
        on_progress: Callable[[], None] | None = None,
    ) -> None:
        """Type text visibly via real SendInput with \\t, \\n, and {key}/{ctrl+key} support.

        Uses adaptive pacing (5ms on classic Win32 apps like Word/Excel, 12ms on WinUI 3 apps
        like Notepad), checks Ctrl+Alt+Esc (`should_abort`) on every character, and refreshes
        the input-lock watchdog (`on_progress`) every 80 characters on long documents.
        """
        if not IS_WINDOWS or not text:
            return
        segments = parse_type_text_segments(text)
        chars_typed = 0
        for kind, payload in segments:
            if should_abort is not None and should_abort():
                return
            if kind == "hotkey":
                assert isinstance(payload, list)
                self.hotkey(payload)
                time.sleep(0.035 if payload in (["enter"], ["return"]) else 0.020)
            else:
                assert isinstance(payload, str)
                for ch in payload:
                    if should_abort is not None and should_abort():
                        return
                    self._send_unicode_char(ch)
                    chars_typed += 1
                    if on_progress is not None and chars_typed % 80 == 0:
                        on_progress()
                    if char_delay_s > 0:
                        time.sleep(char_delay_s)

    def hotkey(self, keys: list[str]) -> None:
        if not IS_WINDOWS or not keys:
            return
        vks: list[int] = []
        for key in keys:
            k = key.strip().lower()
            if k in VK_MAP:
                vks.append(VK_MAP[k])
            elif len(k) == 1:
                vks.append(ord(k.upper()))
            else:
                raise ValueError(f"Unsupported key name: {key}")

        # Send key-downs with a brief 20ms hold so OS shortcuts like Alt+Tab register reliably
        downs = [
            _INPUT(type=_INPUT_KEYBOARD, union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk)))
            for vk in vks
        ]
        ups = [
            _INPUT(
                type=_INPUT_KEYBOARD,
                union=_INPUT_UNION(ki=_KEYBDINPUT(wVk=vk, dwFlags=_KEYEVENTF_KEYUP)),
            )
            for vk in reversed(vks)
        ]
        _send_inputs(downs)
        if len(vks) > 1:
            time.sleep(0.025)
        _send_inputs(ups)

    def scroll(self, x: int, y: int, delta: int) -> None:
        if not IS_WINDOWS:
            return
        self._move_mouse(x, y)
        wheel_amt = int(delta) * 120
        inp = _INPUT(
            type=_INPUT_MOUSE,
            union=_INPUT_UNION(
                mi=_MOUSEINPUT(mouseData=ctypes.c_ulong(wheel_amt).value, dwFlags=_MOUSEEVENTF_WHEEL)
            ),
        )
        _send_inputs([inp])

    def focus(self, hwnd: int) -> bool:
        return focus_window(hwnd)
