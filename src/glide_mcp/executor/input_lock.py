"""Low-level Win32 user input locker during active task execution (zero admin rights required).

While `glideX` is executing a `run_action_batch`:
- Blocks physical user mouse & keyboard input so accidental bumps never disrupt execution.
- Allows `glideX`'s own injected `SendInput` events (`LLKHF_INJECTED` / `LLMHF_INJECTED`).
- ALWAYS allows the global emergency revoke shortcut (`Ctrl+Alt+Esc`), which immediately
  triggers the kill-switch and unlocks input.
- Triple fail-safe: `try/finally` context manager + hard watchdog auto-unlock timeout +
  Windows kernel `Ctrl+Alt+Del` always remains active.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import sys
import threading
import time
from contextlib import contextmanager
from typing import Callable, Iterator

IS_WINDOWS = sys.platform == "win32"

_WH_KEYBOARD_LL = 13
_WH_MOUSE_LL = 14
_WM_QUIT = 0x0012
_WM_KEYDOWN = 0x0100
_WM_SYSKEYDOWN = 0x0104

_VK_ESCAPE = 0x1B
_VK_CONTROL = 0x11
_VK_LCONTROL = 0xA2
_VK_RCONTROL = 0xA3
_VK_MENU = 0x12
_VK_LMENU = 0xA4
_VK_RMENU = 0xA5

_LLKHF_INJECTED = 0x00000010
_LLMHF_INJECTED = 0x00000001


def should_block_keyboard_event(
    vk_code: int,
    flags: int,
    ctrl_down: bool,
    alt_down: bool,
) -> tuple[bool, bool]:
    """Pure decision helper for WH_KEYBOARD_LL.

    Returns (block_event, is_emergency_revoke).
    - Injected events (from glideX SendInput): NEVER blocked.
    - Physical Ctrl+Alt+Esc: NEVER blocked, signals emergency revoke!
    - Physical Ctrl/Alt modifier state tracking keys: allowed only to detect combo? No,
      we check GetAsyncKeyState and swallow physical keys so user typing can't leak.
    - All other physical keyboard events: BLOCKED while locked.
    """
    if flags & _LLKHF_INJECTED:
        return (False, False)

    if vk_code == _VK_ESCAPE and ctrl_down and alt_down:
        return (False, True)

    return (True, False)


def should_block_mouse_event(flags: int) -> bool:
    """Pure decision helper for WH_MOUSE_LL.

    Allows injected mouse events from glideX SendInput; blocks physical user mouse input.
    """
    return not bool(flags & _LLMHF_INJECTED)


if IS_WINDOWS:
    _user32 = ctypes.windll.user32
    _kernel32 = ctypes.windll.kernel32
    _LRESULT = ctypes.c_ssize_t
    _HOOKPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_int, wt.WPARAM, wt.LPARAM)

    class _KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wt.DWORD),
            ("scanCode", wt.DWORD),
            ("flags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
        ]

    class _MSLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("pt", wt.POINT),
            ("mouseData", wt.DWORD),
            ("flags", wt.DWORD),
            ("time", wt.DWORD),
            ("dwExtraInfo", ctypes.POINTER(ctypes.c_ulong)),
        ]

    _user32.SetWindowsHookExW.argtypes = [ctypes.c_int, _HOOKPROC, wt.HINSTANCE, wt.DWORD]
    _user32.SetWindowsHookExW.restype = wt.HHOOK
    _user32.CallNextHookEx.argtypes = [wt.HHOOK, ctypes.c_int, wt.WPARAM, wt.LPARAM]
    _user32.CallNextHookEx.restype = _LRESULT
    _user32.UnhookWindowsHookEx.argtypes = [wt.HHOOK]
    _user32.UnhookWindowsHookEx.restype = wt.BOOL
    _user32.GetAsyncKeyState.argtypes = [ctypes.c_int]
    _user32.GetAsyncKeyState.restype = ctypes.c_short


class UserInputLocker:
    """Locks physical user mouse & keyboard during batch execution while keeping Ctrl+Alt+Esc live."""

    def __init__(
        self,
        enabled: bool = True,
        max_lock_seconds: float = 25.0,
        on_emergency_revoke: Callable[[str], None] | None = None,
    ) -> None:
        self.enabled = enabled
        self.max_lock_seconds = max(1.0, min(max_lock_seconds, 60.0))
        self._on_emergency_revoke = on_emergency_revoke
        self._lock = threading.Lock()
        self._active = False
        self._thread: threading.Thread | None = None
        self._thread_id: int = 0
        self._ready_evt = threading.Event()
        self._ctrl_down = False
        self._alt_down = False

    @property
    def is_locked(self) -> bool:
        with self._lock:
            return self._active

    def _run_hook_loop(self) -> None:
        if not IS_WINDOWS:
            self._ready_evt.set()
            return

        self._thread_id = int(_kernel32.GetCurrentThreadId())
        kb_hook = None
        ms_hook = None
        self._ctrl_down = False
        self._alt_down = False

        def _kb_proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                info = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                vk = int(info.vkCode)
                flags = int(info.flags)
                is_injected = bool(flags & _LLKHF_INJECTED)
                is_down = w_param in (_WM_KEYDOWN, _WM_SYSKEYDOWN)

                if not is_injected:
                    if vk in (_VK_CONTROL, _VK_LCONTROL, _VK_RCONTROL):
                        self._ctrl_down = is_down
                    elif vk in (_VK_MENU, _VK_LMENU, _VK_RMENU):
                        self._alt_down = is_down

                ctrl_now = self._ctrl_down or bool(_user32.GetAsyncKeyState(_VK_CONTROL) & 0x8000)
                alt_now = self._alt_down or bool(_user32.GetAsyncKeyState(_VK_MENU) & 0x8000)

                block, revoke = should_block_keyboard_event(vk, flags, ctrl_now, alt_now)
                if revoke:
                    # Emergency revoke: post WM_QUIT to unhook immediately and notify policy!
                    _user32.PostThreadMessageW(self._thread_id, _WM_QUIT, 0, 0)
                    if self._on_emergency_revoke is not None:
                        threading.Thread(
                            target=self._on_emergency_revoke,
                            args=("Emergency revoke shortcut (Ctrl+Alt+Esc) pressed",),
                            daemon=True,
                        ).start()
                    return _user32.CallNextHookEx(kb_hook, n_code, w_param, l_param)
                if block:
                    return 1
            return _user32.CallNextHookEx(kb_hook, n_code, w_param, l_param)

        def _ms_proc(n_code: int, w_param: int, l_param: int) -> int:
            if n_code >= 0 and l_param:
                info = ctypes.cast(l_param, ctypes.POINTER(_MSLLHOOKSTRUCT)).contents
                if should_block_mouse_event(int(info.flags)):
                    return 1
            return _user32.CallNextHookEx(ms_hook, n_code, w_param, l_param)

        # Keep strong references to ctypes callbacks for the lifetime of the hooks
        kb_cb = _HOOKPROC(_kb_proc)
        ms_cb = _HOOKPROC(_ms_proc)

        try:
            kb_hook = _user32.SetWindowsHookExW(_WH_KEYBOARD_LL, kb_cb, None, 0)
            ms_hook = _user32.SetWindowsHookExW(_WH_MOUSE_LL, ms_cb, None, 0)
            self._ready_evt.set()

            # Watchdog timer guarantees hooks are ALWAYS removed even if caller stalls
            timer_id = _user32.SetTimer(None, 0, int(self.max_lock_seconds * 1000), None)
            msg = wt.MSG()
            deadline = time.monotonic() + self.max_lock_seconds
            while time.monotonic() < deadline:
                ret = _user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:  # WM_QUIT (0) or error (-1)
                    break
                if msg.message == 0x0113:  # WM_TIMER watchdog fired
                    break
                _user32.TranslateMessage(ctypes.byref(msg))
                _user32.DispatchMessageW(ctypes.byref(msg))
            if timer_id:
                _user32.KillTimer(None, timer_id)
        finally:
            if kb_hook:
                _user32.UnhookWindowsHookEx(kb_hook)
            if ms_hook:
                _user32.UnhookWindowsHookEx(ms_hook)
            with self._lock:
                self._active = False
                self._thread_id = 0

    def acquire(self) -> None:
        if not self.enabled or not IS_WINDOWS:
            return
        with self._lock:
            if self._active:
                return
            self._active = True
            self._ready_evt.clear()
            self._thread = threading.Thread(target=self._run_hook_loop, daemon=True)
            self._thread.start()
        self._ready_evt.wait(timeout=0.5)

    def release(self) -> None:
        with self._lock:
            tid = self._thread_id
            t = self._thread
            self._active = False
        if IS_WINDOWS and tid:
            try:
                _user32.PostThreadMessageW(tid, _WM_QUIT, 0, 0)
            except Exception:
                pass
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=0.5)

    @contextmanager
    def locked(self) -> Iterator[None]:
        self.acquire()
        try:
            yield
        finally:
            self.release()
