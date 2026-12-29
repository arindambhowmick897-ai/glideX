"""Universal FastMCP server for Glide MCP.

Works with any MCP-compatible AI agent (Antigravity, Claude Desktop / Claude Code,
Cursor, Windsurf, etc.) over local stdio transport.

Behavior:
- Explicit opt-in: agents activate Glide MCP when the user mentions it or types a
  command in the hovering Floating Bar.
- No per-window approval gate: full-screen real-time mouse & keyboard control across
  all apps and the Start Menu / taskbar, EXCEPT Banking/Payments and WhatsApp (which
  require asking the user first).
- Always acts visually on screen via real mouse/keyboard — never silently via shell.
"""

from __future__ import annotations

import asyncio
import atexit
import re
import signal
import subprocess
import sys
import time
from typing import Any, Callable

try:
    # mcp >= 2.0
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    # mcp 1.x fallback
    from mcp.server.fastmcp import FastMCP  # type: ignore[no-redef]

from glide_mcp.bootstrap import OllamaBootstrapStatus, ensure_ollama_ready
from glide_mcp.config import GlideConfig
from glide_mcp.executor.actions import InputDriver, Win32InputDriver
from glide_mcp.executor.batch import BatchExecutor
from glide_mcp.executor.direct_agent import DirectOnScreenAgent
from glide_mcp.executor.input_lock import UserInputLocker
from glide_mcp.ipc import LocalIPCServer
from glide_mcp.memory.local_llm import LocalLLMBackend, OllamaBackend
from glide_mcp.memory.skill_cache import LocalSkillCache
from glide_mcp.memory.summary import RollingStateMemory
from glide_mcp.models import (
    ActionStep,
    ActionType,
    BoundingBox,
    SessionMode,
    TeachStep,
    UISnapshot,
    WindowInfo,
)
from glide_mcp.perception.hittest import HitTestResult
from glide_mcp.perception.local_vision import LocalVisionAnalyzer
from glide_mcp.perception.ocr import extract_ocr_elements, is_ocr_available
from glide_mcp.perception.screen import (
    LiveScreenMonitor,
    capture_compact_jpeg_base64,
    capture_window_region,
)
from glide_mcp.perception.uia import extract_uia_snapshot, is_browser_process
from glide_mcp.perception.web_reader import fetch_page_summary as _fetch_page_summary_impl
from glide_mcp.perception.windows import (
    focus_window,
    get_foreground_window,
    get_virtual_screen_rect,
    get_window_info,
    list_visible_windows,
)
from glide_mcp.security import SecurityPolicyEngine


_TEACH_INTENT_RE = re.compile(
    r"\b("
    r"teach|explain|analy[sz]e|analysis|walk\s+me\s+through|guide\s+me|"
    r"how\s+(?:do|does|to)\s+(?:i\s+)?(?:use|work|make|create|set\s*up)|"
    r"what\s+(?:does|is)\s+(?:this|the)\s+(?:site|website|page|app|tool|button)|"
    r"tell\s+me\s+(?:everything\s+)?about|show\s+me\s+(?:with\s+arrows|how|what)|"
    r"inspect\s+(?:this|the)\s+(?:page|site|website|app)|overview\s+of\s+(?:this|the)"
    r")\b",
    flags=re.IGNORECASE,
)


def is_teach_or_analyze_prompt(prompt: str) -> bool:
    """Detect when a user asks to teach, explain, or deeply analyze a website/app."""
    return bool(_TEACH_INTENT_RE.search((prompt or "").strip()))


class GlideSessionController:
    """Core orchestrator behind the MCP tools (cleanly testable without stdio)."""

    def __init__(
        self,
        config: GlideConfig | None = None,
        policy: SecurityPolicyEngine | None = None,
        driver: InputDriver | None = None,
        llm_backend: LocalLLMBackend | None = None,
        window_lookup_fn: Callable[[int], WindowInfo | None] | None = None,
        window_list_fn: Callable[[], list[WindowInfo]] | None = None,
        foreground_fn: Callable[[], WindowInfo | None] | None = None,
        snapshot_fn: Callable[[WindowInfo], UISnapshot] | None = None,
        ollama_bootstrap_fn: Callable[..., OllamaBootstrapStatus] | None = None,
        skill_cache: LocalSkillCache | None = None,
        hittest_fn: Callable[[int, int], HitTestResult] | None = None,
        vision_analyzer: LocalVisionAnalyzer | None = None,
    ) -> None:
        self.config = config or GlideConfig()
        self.policy = policy or SecurityPolicyEngine(self.config)
        # async_llm=True removes the 2.2s blocking Ollama wait on every tool call!
        self.memory = RollingStateMemory(self.config, llm_backend=llm_backend, async_llm=True)
        self._window_lookup_fn = window_lookup_fn or (
            lambda hwnd: get_window_info(hwnd, policy=self.policy)
        )
        self._window_list_fn = window_list_fn or (
            lambda: list_visible_windows(policy=self.policy, include_blocked=False)
        )
        self._foreground_fn = foreground_fn or (
            lambda: get_foreground_window(policy=self.policy)
        )
        self._custom_snapshot_fn = snapshot_fn
        self._ollama_bootstrap_fn = ollama_bootstrap_fn or ensure_ollama_ready
        self._custom_llm_injected = llm_backend is not None

        self.screen_monitor = LiveScreenMonitor(fps=8.0)
        resolved_driver = driver or Win32InputDriver()
        should_lock = (
            self.config.lock_user_input_during_batch
            and isinstance(resolved_driver, Win32InputDriver)
        )
        self.input_locker = UserInputLocker(
            enabled=should_lock,
            max_lock_seconds=self.config.task_lock_watchdog_seconds,
            on_emergency_revoke=self._on_pause_shortcut,
        )
        self.executor = BatchExecutor(
            policy=self.policy,
            config=self.config,
            driver=resolved_driver,
            snapshot_fn=self._capture_snapshot_internal,
            foreground_fn=self._resolve_active_window,
            hittest_fn=hittest_fn,
            screen_monitor=self.screen_monitor,
            input_locker=self.input_locker,
        )
        self.skill_cache = skill_cache or LocalSkillCache()
        self.direct_agent = DirectOnScreenAgent(
            policy=self.policy,
            executor=self.executor,
            llm_getter=lambda: self.memory.llm,
            snapshot_getter=self._safe_current_snapshot,
            skill_cache=self.skill_cache,
        )
        self.vision_analyzer = vision_analyzer or LocalVisionAnalyzer(self.config)
        self.ipc = LocalIPCServer(
            host=self.config.ipc_host,
            port=self.config.ipc_port,
            on_event=self._on_bar_event,
        )
        self._bar_proc: subprocess.Popen[bytes] | None = None
        self._session_active: bool = False
        self._user_locked_mode: SessionMode | None = None
        self._last_snapshot: UISnapshot | None = None
        self._watcher_running: bool = False
        self._last_watched_key: tuple[int, str] | None = None
        self._auto_read_count: int = 0
        self._last_auto_read_title: str | None = None
        # Track active MCP tool calls + last activity so if user forcibly cancels the agent
        # during a thinking gap (when no tool is in flight), the orb auto-closes cleanly
        # without ever cutting off a 30-60s screenshot read or batch planning turn!
        self._active_mcp_calls: int = 0
        self._last_mcp_activity: float = 0.0
        self._idle_close_seconds: float = 90.0

    def _touch_mcp_activity(self) -> None:
        self._last_mcp_activity = time.monotonic()

    def _begin_mcp_call(self) -> None:
        self._active_mcp_calls += 1
        self._last_mcp_activity = time.monotonic()

    def _end_mcp_call(self) -> None:
        self._active_mcp_calls = max(0, self._active_mcp_calls - 1)
        self._last_mcp_activity = time.monotonic()

    def _start_window_watcher(self) -> None:
        if self._watcher_running:
            return
        self._watcher_running = True
        import threading

        threading.Thread(target=self._window_watch_loop, daemon=True).start()

    def _stop_window_watcher(self) -> None:
        self._watcher_running = False
        self._last_watched_key = None

    def _poll_window_watcher_once(self) -> bool:
        """Detect active app or browser-tab changes and auto-read UIA (skipping Banking/WhatsApp)."""
        if not self._session_active or self.policy.is_killed or self.input_locker.is_task_locked:
            return False
        win = self._resolve_active_window()
        if win is None:
            return False
        key = (win.hwnd, win.title)
        if key == self._last_watched_key:
            return False
        self._last_watched_key = key

        # Strictly skip Banking / Payments & WhatsApp!
        if not self.policy.check_window_sensitivity(win).allowed:
            self.memory.record_step(f"Skipped restricted window/tab: '{win.title}'")
            return False

        snap = self._capture_snapshot_internal(win)
        self._last_snapshot = snap
        self.memory.attached_window = win.title
        self.memory.record_snapshot(snap)
        self._auto_read_count += 1
        self._last_auto_read_title = win.title
        return True

    def _window_watch_loop(self) -> None:
        while self._watcher_running and self._session_active:
            try:
                # Auto-close orphan orb if agent was forcibly cancelled during a thinking gap
                # (only when Floating Bar was actually launched & no MCP tool has run for 25s)
                if (
                    self._bar_proc is not None
                    and self._active_mcp_calls == 0
                    and self._last_mcp_activity > 0.0
                    and (time.monotonic() - self._last_mcp_activity) >= self._idle_close_seconds
                ):
                    self.end_session()
                    break
                self._poll_window_watcher_once()
            except Exception:
                pass
            time.sleep(0.35)

    def _safe_current_snapshot(self) -> UISnapshot | None:
        win = self._resolve_active_window()
        if win is None:
            return self._last_snapshot
        if not self.policy.check_window_sensitivity(win).allowed:
            return UISnapshot(window=win, elements=[])
        snap = self._capture_snapshot_internal(win)
        self._last_snapshot = snap
        return snap

    @property
    def is_active(self) -> bool:
        return self._session_active

    def _resolve_active_window(self) -> WindowInfo | None:
        """Resolve whichever real window is currently active (skipping glideX orb & Recording toolbar)."""
        fg = self._foreground_fn()
        if fg is not None and not fg.title.startswith(
            ("glideX Floating Bar", "Glide MCP", "Recording toolbar")
        ):
            return fg
        if self.policy.approved_window is not None:
            refreshed = self._window_lookup_fn(self.policy.approved_window.hwnd)
            if refreshed is not None and refreshed.is_visible and refreshed.rect.width > 0:
                return refreshed
            # Approved hwnd closed (e.g. Office splash window transitioned to main editor) -> clear stale ref
            self.policy.revoke_window()
        windows = self._window_list_fn()
        return windows[0] if windows else None

    def _capture_snapshot_internal(self, window: WindowInfo) -> UISnapshot:
        if self._custom_snapshot_fn is not None:
            return self._custom_snapshot_fn(window)

        only_web = (
            self.policy.mode == SessionMode.TEACH
            and is_browser_process(window.process_name)
        )
        snap = extract_uia_snapshot(
            window,
            max_depth=self.config.max_uia_depth,
            max_elements=self.config.max_ui_elements,
            only_webpage_content=only_web,
        )
        if len(snap.elements) < 6 and is_ocr_available():
            try:
                img, cap_ms = capture_window_region(window.rect)
                ocr_els, ocr_ms = extract_ocr_elements(
                    img, window, start_index=len(snap.elements) + 1
                )
                if ocr_els:
                    snap.elements.extend(ocr_els)
                    snap.perception_source = "hybrid" if snap.total_raw_nodes > 0 else "ocr"
                    snap.capture_ms = round(snap.capture_ms + cap_ms + ocr_ms, 2)
            except Exception:
                pass
        return snap

    def _run_bar_command_directly(self, text: str) -> None:
        self.ipc.broadcast({"type": "task_state", "running": True})
        try:
            reply, res = self.direct_agent.handle_command(text)
            if res is not None:
                self.memory.record_batch_result(res)
            self.ipc.broadcast({"type": "task_state", "running": False})
            # Always reply to the user when they type in the chat box (never silent!)
            if reply:
                self.ipc.broadcast({"type": "show_reply", "message": reply})
        finally:
            self.ipc.broadcast({"type": "task_state", "running": False})

    def _on_pause_shortcut(self, reason: str = "Paused by user (Ctrl+Alt+Esc)") -> None:
        """Instant Pause & Redirect: halt current batch mid-step, unlock mouse/keyboard,
        and pop open the bottom-right orb so the user can type a correction without reconnecting."""
        self.policy.trigger_pause(reason)
        self.input_locker.release_task_lock()
        self.memory.record_step(f"Paused for redirect: {reason}")
        self.ipc.broadcast({"type": "task_state", "running": False})
        self.ipc.broadcast(
            {
                "type": "paused_for_redirect",
                "message": "Paused (Ctrl+Alt+Esc) — type a new instruction to redirect, or click × to stop.",
            }
        )

    def _on_bar_event(self, msg: dict[str, Any]) -> None:
        mtype = msg.get("type")
        if mtype == "user_prompt":
            raw_mode = msg.get("mode")
            if raw_mode is not None:
                try:
                    prompt_mode = SessionMode(str(raw_mode).strip().lower())
                    self._user_locked_mode = prompt_mode
                    self.policy.set_mode(prompt_mode)
                    self.memory.mode = prompt_mode
                except ValueError:
                    pass
            text = str(msg.get("text") or "").strip()
            if text:
                if self.policy.is_paused:
                    self.policy.resume_from_pause()
                self.memory.set_prompt(text)
                # Only run DirectOnScreenAgent when IPC did NOT enqueue for a waiting MCP agent
                if not msg.get("_enqueued_for_agent") and self._session_active:
                    import threading

                    threading.Thread(
                        target=self._run_bar_command_directly,
                        args=(text,),
                        daemon=True,
                    ).start()
        elif mtype == "human_confirmed":
            kind = str(msg.get("kind") or "")
            if kind == "restricted_window":
                hwnd = int(msg.get("hwnd") or 0)
                if hwnd:
                    self.policy.confirm_restricted_window(hwnd)
                    self.memory.record_step(f"Human approved restricted window hwnd={hwnd} on orb")
            elif kind == "destructive":
                self.policy.confirm_destructive_once()
                self.memory.record_step("Human approved one-shot destructive action on orb")
        elif mtype == "window_approved":
            hwnd = int(msg.get("hwnd") or 0)
            win = self._window_lookup_fn(hwnd)
            if win is not None:
                decision = self.policy.approve_window(win)
                if decision.allowed:
                    self.memory.set_window(win.title)
                    focus_window(win.hwnd)
        elif mtype == "window_revoked":
            self.policy.revoke_window()
            self.memory.set_window(None)
            self._last_snapshot = None
        elif mtype == "mode_changed":
            try:
                new_mode = SessionMode(str(msg.get("mode")))
                self._user_locked_mode = new_mode
                self.policy.set_mode(new_mode)
                self.memory.mode = new_mode
                self.memory.record_step(f"Switched mode to {new_mode.value.upper()}")
            except ValueError:
                pass
        elif mtype == "pause_redirect":
            reason = str(msg.get("reason") or "Paused by user (Ctrl+Alt+Esc)")
            self._on_pause_shortcut(reason)
        elif mtype == "kill_switch":
            reason = str(msg.get("reason") or "Floating bar kill switch")
            self.input_locker.release_task_lock()
            self.policy.trigger_kill_switch(reason)
            self.memory.record_step(f"Emergency stop: {reason}")
            self._last_snapshot = None
        elif mtype == "bar_closed":
            self.policy.revoke_window()
            self._session_active = False
            self._last_snapshot = None

    def _launch_floating_bar(self, mode: SessionMode) -> bool:
        if not self.config.auto_launch_bar:
            return False
        if self._bar_proc is not None and self._bar_proc.poll() is None:
            return True
        port = self.ipc.start()
        cmd = [
            sys.executable,
            "-m",
            "glide_mcp.ui.floating_bar",
            "--host",
            self.config.ipc_host,
            "--port",
            str(port),
            "--token",
            self.ipc.token,
            "--mode",
            mode.value,
        ]
        try:
            self._bar_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            return True
        except Exception:
            return False

    def start_session(
        self,
        mode: str = "act",
        goal: str = "",
        include_initial_state: bool = True,
    ) -> dict[str, Any]:
        """Start Glide MCP immediately in 'act' or 'teach' mode AND return live UI state in 1 call."""
        session_mode = SessionMode(mode.strip().lower())
        # Never overwrite a mode the user explicitly chose in the orb during an active session
        if self._session_active and self._user_locked_mode is not None:
            session_mode = self._user_locked_mode
        self.policy.reset_kill_switch()
        self.policy.set_mode(session_mode)
        self.memory.reset(mode=session_mode, goal=goal)
        self._session_active = True
        self._last_mcp_activity = time.monotonic()

        ollama_info: dict[str, Any] = {"status": "disabled"}
        if (
            not self._custom_llm_injected
            and self.config.llm_backend in ("auto", "ollama")
            and self.config.auto_start_ollama
        ):
            boot = self._ollama_bootstrap_fn(
                base_url=self.config.ollama_url,
                preferred_model=self.config.ollama_model,
                auto_start=self.config.auto_start_ollama,
                auto_pull=self.config.auto_pull_ollama_model,
            )
            if boot.running and boot.active_model:
                self.memory.llm = OllamaBackend(
                    base_url=self.config.ollama_url,
                    model=boot.active_model,
                    timeout=self.config.llm_timeout_seconds,
                )
            ollama_info = {
                "installed": boot.installed,
                "running": boot.running,
                "auto_started": boot.auto_started,
                "model_ready": boot.model_ready,
                "active_model": boot.active_model,
                "pull_started": boot.pull_started,
                "detail": boot.detail,
            }

        port = self.ipc.start()
        if self.config.auto_launch_bar:
            self.screen_monitor.start()
            self._start_window_watcher()
        bar_launched = self._launch_floating_bar(session_mode)

        llm_note = (
            f" | Local LLM: {ollama_info['active_model']}"
            if ollama_info.get("running") and ollama_info.get("active_model")
            else ""
        )
        self.ipc.broadcast(
            {
                "type": "session_update",
                "mode": session_mode.value,
                "status": (
                    f"{session_mode.value.upper()} mode ready{llm_note} — type any command here."
                ),
            }
        )

        initial_state = (
            self.get_session_state(include_ui_tree=True) if include_initial_state else None
        )
        summary = self.memory.build_summary()
        return {
            "status": "started",
            "mode": session_mode.value,
            "bar_launched": bar_launched,
            "ipc_port": port,
            "ollama": ollama_info,
            "gpu_vision": self.vision_analyzer.get_status(),
            "saved_skills_count": self.skill_cache.count,
            "screen_rect": get_virtual_screen_rect().to_compact(),
            "initial_state": initial_state,
            "next_instruction": (
                "PERSISTENT SESSION ACTIVE: Keep glideX connected by calling "
                "`wait_for_bar_prompt(timeout_seconds=120)` after completing each command, "
                "looping continuously until the user explicitly asks to disconnect / end_session "
                "or clicks Stop on the orb. Act VISIBLY ON SCREEN via `run_action_batch` (never "
                "shell commands). Only ask before touching Banking/Payments or WhatsApp."
            ),
            "rolling_summary": summary.summary_text,
        }

    def end_session(self) -> dict[str, Any]:
        """Stop session, clear state, unlock input, and close the Floating Bar completely."""
        self.input_locker.release_task_lock()
        self.policy.revoke_window()
        self._session_active = False
        self._user_locked_mode = None
        self._last_snapshot = None
        self._stop_window_watcher()
        self.screen_monitor.stop()
        self.ipc.broadcast({"type": "clear_teach_overlay"})
        self.ipc.broadcast({"type": "close_bar"})
        proc = self._bar_proc
        self._bar_proc = None
        if proc is not None and proc.poll() is None:
            try:
                proc.wait(timeout=0.35)
            except Exception:
                try:
                    proc.terminate()
                    proc.wait(timeout=0.5)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass
        self.ipc.stop()
        return {"status": "ended", "window_access_revoked": True, "orb_closed": True}

    def list_windows(self) -> dict[str, Any]:
        """List all visible open desktop windows (flagging any restricted Banking/WhatsApp windows)."""
        windows = self._window_list_fn()
        return {
            "count": len(windows),
            "screen_rect": get_virtual_screen_rect().to_compact(),
            "windows": [
                {
                    "hwnd": w.hwnd,
                    "title": w.title,
                    "process_name": w.process_name,
                    "rect": w.rect.to_compact(),
                }
                for w in windows
            ],
            "policy_note": (
                "You can focus or interact with any window directly on screen. "
                "Banking/Payments and WhatsApp are restricted — ask the user before interacting with them."
            ),
        }

    def approve_window(self, hwnd: int, allow_restricted: bool = False) -> dict[str, Any]:
        """Focus a specific window. For Banking/WhatsApp, sends a 1-click confirmation card to
        the Floating Orb so only the human can unlock it (blocks prompt-injection bypass)."""
        win = self._window_lookup_fn(hwnd)
        if win is None:
            return {"allowed": False, "reason": f"Window hwnd={hwnd} not found."}
        decision = self.policy.approve_window(
            win, allow_restricted=allow_restricted, human_verified=False
        )
        if not decision.allowed:
            if decision.ask_user_first:
                self.ipc.broadcast(
                    {
                        "type": "request_human_confirm",
                        "kind": "restricted_window",
                        "hwnd": win.hwnd,
                        "detail": f"Allow glideX on '{win.title}' ({win.process_name})?",
                    }
                )
            return {
                "allowed": False,
                "ask_user_first": decision.ask_user_first,
                "reason": decision.reason,
            }

        self.memory.set_window(win.title)
        focus_window(win.hwnd)
        self.ipc.broadcast(
            {
                "type": "session_update",
                "mode": self.policy.mode.value,
                "approved_window": win.model_dump(),
                "status": f"Focused '{win.title}'",
            }
        )
        return {
            "allowed": True,
            "focused_window": win.model_dump(),
            "rolling_summary": self.memory.build_summary().summary_text,
        }

    def revoke_window(self) -> dict[str, Any]:
        """Clear focused window preference, unlock input, and clear restricted confirmations."""
        self.input_locker.release_task_lock()
        self.policy.revoke_window()
        self.memory.set_window(None)
        self._last_snapshot = None
        self.ipc.broadcast({"type": "clear_teach_overlay"})
        return {"revoked": True}

    def get_session_state(
        self,
        include_ui_tree: bool = True,
        target_hwnd: int | None = None,
    ) -> dict[str, Any]:
        """Return compact rolling summary + pruned UI tree of the active on-screen window (no approval required)."""
        self._touch_mcp_activity()
        pending = self.ipc.pop_prompt_nowait()
        if pending:
            self.memory.set_prompt(pending)

        target_win: WindowInfo | None = None
        if target_hwnd is not None:
            target_win = self._window_lookup_fn(target_hwnd)
        if target_win is None:
            target_win = self._resolve_active_window()

        perm = self.policy.check_perception_allowed(target_window=target_win)
        if not perm.allowed:
            summary = self.memory.build_summary()
            return {
                "allowed": False,
                "ask_user_first": perm.ask_user_first,
                "reason": perm.reason,
                "mode": self.policy.mode.value,
                "pending_prompt": self.memory.pending_prompt,
                "rolling_summary": summary.summary_text,
                "summary_tokens": summary.estimated_tokens,
            }

        compact_ui = ""
        page_url: str | None = None
        capture_ms = 0.0
        element_count = 0
        pruned_nodes = 0
        if include_ui_tree and target_win is not None:
            self.memory.attached_window = target_win.title
            snap = self._capture_snapshot_internal(target_win)
            self._last_snapshot = snap
            self.memory.record_snapshot(snap)
            compact_ui = snap.to_compact_text(self.config.max_ui_elements)
            page_url = snap.page_url
            capture_ms = snap.capture_ms
            element_count = len(snap.elements)
            pruned_nodes = snap.pruned_nodes

        open_wins = [
            f"{w.hwnd}:{w.title[:35]}({w.process_name})"
            for w in self._window_list_fn()[:12]
        ]

        summary = self.memory.build_summary()
        return {
            "allowed": True,
            "mode": self.policy.mode.value,
            "screen_rect": get_virtual_screen_rect().to_compact(),
            "active_window": (
                {
                    "hwnd": target_win.hwnd,
                    "title": target_win.title,
                    "process_name": target_win.process_name,
                    "rect": target_win.rect.to_compact(),
                }
                if target_win
                else None
            ),
            "open_windows": open_wins,
            "pending_prompt": self.memory.pending_prompt,
            "rolling_summary": summary.summary_text,
            "summary_tokens": summary.estimated_tokens,
            "summary_backend": summary.backend_used,
            "ui_tree_compact": compact_ui,
            "page_url": page_url,
            "ui_element_count": element_count,
            "ui_pruned_nodes": pruned_nodes,
            "capture_ms": capture_ms,
            "live_monitor": self.screen_monitor.stats,
            "auto_reader": {
                "enabled": self._watcher_running,
                "tabs_read": self._auto_read_count,
                "last_window": self._last_auto_read_title,
            },
        }

    async def wait_for_bar_prompt_async(self, timeout_seconds: float = 120.0) -> dict[str, Any]:
        """Async cancellable version of `wait_for_bar_prompt`.

        If the user forcibly stops/cancels agent execution in Antigravity while waiting,
        FastMCP raises `asyncio.CancelledError` here -> we immediately call `end_session()`
        so the Floating Orb disappears in <200ms!
        """
        self.input_locker.release_task_lock()
        self.ipc.broadcast({"type": "task_state", "running": False})
        if not self._session_active or self.policy.is_killed:
            return {
                "received": False,
                "disconnected": True,
                "reason": "Session is no longer active.",
            }

        self._begin_mcp_call()
        self.ipc.set_agent_waiting(+1)
        deadline = time.monotonic() + max(0.1, min(timeout_seconds, 300.0))
        prompt: str | None = None
        try:
            while time.monotonic() < deadline:
                if not self._session_active or self.policy.is_killed:
                    return {
                        "received": False,
                        "disconnected": True,
                        "reason": "Session is no longer active.",
                    }
                prompt = self.ipc.pop_prompt_nowait()
                if prompt is not None:
                    break
                await asyncio.sleep(0.12)
        except asyncio.CancelledError:
            # User clicked Stop ("User cancelled agent execution") -> close orb & disconnect immediately!
            self.end_session()
            raise
        finally:
            self.ipc.set_agent_waiting(-1)
            self._end_mcp_call()

        if prompt is None:
            return {
                "received": False,
                "disconnected": False,
                "session_active": self._session_active,
                "reason": "Still connected (no new orb command yet). Call wait_for_bar_prompt again to stay connected.",
                "rolling_summary": self.memory.build_summary().summary_text,
            }

        if self.ipc.is_disconnect_signal(prompt) or prompt.strip().lower() in (
            "disconnect",
            "disconnect glidex",
            "stop glidex",
            "end session",
            "exit glidex",
        ):
            self.end_session()
            return {
                "received": True,
                "disconnected": True,
                "prompt": "" if self.ipc.is_disconnect_signal(prompt) else prompt,
                "reason": "User requested disconnect — glideX session ended cleanly.",
            }

        if self.policy.is_paused:
            self.policy.resume_from_pause()
        self.memory.set_prompt(prompt)
        mode_suggestion: str | None = None
        if self.policy.mode == SessionMode.ACT:
            if is_teach_or_analyze_prompt(prompt):
                mode_suggestion = (
                    "Tip: Switch glideX to TEACH mode for deeper page analysis, full-page scan, "
                    "webpage-only filtering & guided tech-purple pointer arrows!"
                )
                self.ipc.broadcast({"type": "show_reply", "message": mode_suggestion})
            self.input_locker.acquire_task_lock()
            self.ipc.broadcast({"type": "task_state", "running": True})
        state = self.get_session_state(include_ui_tree=True)
        resp: dict[str, Any] = {
            "received": True,
            "disconnected": False,
            "mode": self.policy.mode.value,
            "prompt": prompt,
            "state": state,
        }
        if mode_suggestion:
            resp["mode_suggestion"] = mode_suggestion
        if self.policy.mode == SessionMode.TEACH:
            page_url = str(state.get("page_url") or "").strip()
            if page_url:
                bg = _fetch_page_summary_impl(page_url)
                if bg.get("ok"):
                    resp["teach_context"] = bg
            resp["mode_note"] = (
                "TEACH mode is active (user-selected). Think deeply and act as an expert product "
                "guide — call `scan_page_for_teach()` first to visibly scroll through the entire "
                "website/app and inspect every section, button, form, and feature from top to bottom, "
                "synthesize WHAT it does, HOW the workflow works, WHY key options matter, and "
                "practical pro-tips, then deliver a rich guided walkthrough via `show_teach_overlay()`. "
                "Do NOT switch to ACT mode until the user changes mode themselves."
            )
        return resp

    def wait_for_bar_prompt(self, timeout_seconds: float = 120.0) -> dict[str, Any]:
        """Keep the MCP agent connected and waiting for the next command typed in the glideX orb.

        Returns `disconnected=True` ONLY when the user explicitly types disconnect/stop/exit
        or closes/stops the orb. On normal timeout while still active, call again to stay connected.
        """
        # Always unlock user mouse/keyboard while waiting for the user to type in the orb
        self.input_locker.release_task_lock()
        self.ipc.broadcast({"type": "task_state", "running": False})
        if not self._session_active or self.policy.is_killed:
            return {
                "received": False,
                "disconnected": True,
                "reason": "Session is no longer active.",
            }

        prompt = self.ipc.wait_for_prompt(timeout=max(0.1, min(timeout_seconds, 300.0)))
        if prompt is None:
            return {
                "received": False,
                "disconnected": False,
                "session_active": self._session_active,
                "reason": "Still connected (no new orb command yet). Call wait_for_bar_prompt again to stay connected.",
                "rolling_summary": self.memory.build_summary().summary_text,
            }

        if self.ipc.is_disconnect_signal(prompt) or prompt.strip().lower() in (
            "disconnect",
            "disconnect glidex",
            "stop glidex",
            "end session",
            "exit glidex",
        ):
            self.end_session()
            return {
                "received": True,
                "disconnected": True,
                "prompt": "" if self.ipc.is_disconnect_signal(prompt) else prompt,
                "reason": "User requested disconnect — glideX session ended cleanly.",
            }

        if self.policy.is_paused:
            self.policy.resume_from_pause()
        self.memory.set_prompt(prompt)
        # In ACT mode, lock physical user input immediately as the new task begins
        if self.policy.mode == SessionMode.ACT:
            self.input_locker.acquire_task_lock()
            self.ipc.broadcast({"type": "task_state", "running": True})
        state = self.get_session_state(include_ui_tree=True)
        resp: dict[str, Any] = {
            "received": True,
            "disconnected": False,
            "mode": self.policy.mode.value,
            "prompt": prompt,
            "state": state,
        }
        if self.policy.mode == SessionMode.TEACH:
            resp["mode_note"] = (
                "TEACH mode is active (user-selected). Continue working in TEACH mode — "
                "call `scan_page_for_teach()` first to visibly scroll through the entire website/app "
                "and inspect every section, button, and feature from top to bottom, then deliver a "
                "detailed walkthrough via `show_teach_overlay()`. Do NOT switch to ACT mode until "
                "the user changes mode themselves."
            )
        return resp

    def show_teach_overlay(
        self,
        steps: list[dict[str, Any]],
        reply_message: str = "",
    ) -> dict[str, Any]:
        """Display scrollable Teach Mode steps in the Floating Bar card + animated click-through
        pointer arrows pointing directly at each step's target button/control on screen."""
        self._touch_mcp_activity()
        # Always unlock user mouse/keyboard when displaying a Teach overlay so user can click Next/Prev or the button!
        self.input_locker.release_task_lock()
        self.ipc.broadcast({"type": "task_state", "running": False})
        target_win = self._resolve_active_window()
        perm = self.policy.check_perception_allowed(target_window=target_win)
        if not perm.allowed:
            return {"shown": False, "ask_user_first": perm.ask_user_first, "reason": perm.reason}

        snap_elements = list(self._last_snapshot.elements) if self._last_snapshot else []
        el_map = {e.id: e for e in snap_elements}
        resolved_steps: list[TeachStep] = []
        for i, raw in enumerate(steps, start=1):
            instr = str(
                raw.get("instruction") or raw.get("description") or raw.get("text") or ""
            ).strip()
            title = str(raw.get("title") or "").strip()
            if not instr and not title:
                continue
            eid = raw.get("element_id")
            target_name = str(raw.get("target_name") or "").strip()
            bbox: BoundingBox | None = None
            if isinstance(raw.get("bbox"), dict):
                try:
                    bbox = BoundingBox(**raw["bbox"])
                except Exception:
                    bbox = None
            elif eid and eid in el_map:
                matched_el = el_map[eid]
                bbox = matched_el.bbox
                # Only populate live UIA target_name when the element actually carries a real UIA Name
                # (synthesized 'Icon Button N' or OCR text boxes have no raw UIA Name in FindFirst)
                if (
                    not target_name
                    and matched_el.source == "uia"
                    and not matched_el.name.startswith("Icon Button ")
                ):
                    target_name = matched_el.name
            elif raw.get("x") is not None and raw.get("y") is not None:
                cx, cy = int(raw["x"]), int(raw["y"])
                bbox = BoundingBox(left=cx - 24, top=cy - 14, right=cx + 24, bottom=cy + 14)
            elif target_name and snap_elements:
                # Fuzzy glyph-stripped match against current top-viewport snapshot when element_id was omitted
                from glide_mcp.perception.hittest import is_element_match

                tn_low = target_name.lower()
                exact_match = next(
                    (e for e in snap_elements if e.name and e.name.strip().lower() == tn_low),
                    None,
                )
                fuzzy_match = exact_match or next(
                    (e for e in snap_elements if e.name and is_element_match(target_name, e.name)),
                    None,
                )
                if fuzzy_match is not None:
                    bbox = fuzzy_match.bbox
                    if not eid:
                        eid = fuzzy_match.id
                    if fuzzy_match.source != "uia" or fuzzy_match.name.startswith("Icon Button "):
                        target_name = ""

            resolved_steps.append(
                TeachStep(
                    step_number=int(raw.get("step_number") or i),
                    element_id=eid,
                    target_name=target_name,
                    bbox=bbox,
                    title=title,
                    instruction=instr,
                    accent_color=str(raw.get("accent_color") or "#9333EA"),
                )
            )

        self.ipc.broadcast(
            {
                "type": "show_teach_overlay",
                "header": reply_message,
                "target_hwnd": target_win.hwnd if target_win else 0,
                "steps": [s.model_dump() for s in resolved_steps],
            }
        )

        self.memory.record_step(f"Displayed {len(resolved_steps)} Teach Mode step(s)")
        immediate_arrows = sum(1 for s in resolved_steps if s.bbox is not None)
        dynamic_arrows = sum(
            1 for s in resolved_steps if s.bbox is not None or bool(s.target_name)
        )
        return {
            "shown": True,
            "steps_rendered": len(resolved_steps),
            "arrows_resolved": dynamic_arrows,
            "arrows_immediate": immediate_arrows,
            "rolling_summary": self.memory.build_summary().summary_text,
        }

    def fetch_page_summary(self, url: str = "") -> dict[str, Any]:
        """Fetch the active webpage (or explicit URL) in the background for fast Teach Mode site analysis."""
        self._touch_mcp_activity()
        target_url = (url or "").strip()
        if not target_url and self._last_snapshot and self._last_snapshot.page_url:
            target_url = self._last_snapshot.page_url
        if not target_url:
            state = self.get_session_state(include_ui_tree=True)
            target_url = str(state.get("page_url") or "").strip()
        if not target_url:
            return {"ok": False, "reason": "No browser URL detected. Pass `url` explicitly or focus a browser tab."}
        res = _fetch_page_summary_impl(target_url)
        if res.get("ok"):
            self.memory.record_step(f"Analyzed webpage in background: {res.get('title') or target_url}")
        return res

    def scan_page_for_teach(
        self,
        max_scrolls: int = 8,
        scroll_delta: int = -6,
        return_to_top: bool = True,
    ) -> dict[str, Any]:
        """Visibly scroll through the open website or scrollable app in Teach Mode, capturing and
        deduplicating all sections, headings, text, and interactive controls from top to bottom so
        you can give a complete, detailed walkthrough without missing below-the-fold content."""
        self._touch_mcp_activity()
        target_win = self._resolve_active_window()
        if target_win is None:
            return {"ok": False, "reason": "No active window found to scan."}

        perm = self.policy.check_perception_allowed(target_window=target_win)
        if not perm.allowed:
            return {
                "ok": False,
                "ask_user_first": perm.ask_user_first,
                "reason": perm.reason,
            }

        clamped_scrolls = max(1, min(int(max_scrolls), 12))
        step_delta = int(scroll_delta) if int(scroll_delta) < 0 else -abs(int(scroll_delta) or 6)
        cx, cy = target_win.rect.center

        self.ipc.broadcast({"type": "clear_teach_overlay"})
        self.ipc.broadcast({"type": "task_state", "running": True})

        # Ensure the taught window is raised to the foreground before mouse-wheel scanning
        # (e.g. right after the user typed their prompt inside the glideX Floating Bar!)
        if target_win.hwnd:
            self.executor.run_batch(
                steps=[ActionStep(action=ActionType.FOCUS, target_hwnd=target_win.hwnd, wait_ms=60)],
                initial_snapshot=self._last_snapshot,
                stop_on_failure=False,
                skip_post_snapshot=True,
            )
        # Re-read fresh window center in case window state updated on focus
        refreshed_win = self._window_lookup_fn(target_win.hwnd) if target_win.hwnd else None
        if refreshed_win is not None:
            target_win = refreshed_win
            cx, cy = target_win.rect.center

        seen_keys: set[tuple[str, str]] = set()
        sections: list[dict[str, Any]] = []
        interactive_controls: list[dict[str, Any]] = []
        interactive_roles = {
            "Button",
            "Link",
            "Input",
            "Tab",
            "MenuItem",
            "CheckBox",
            "Radio",
            "ComboBox",
            "Slider",
            "Spinner",
            "Toggle",
        }

        def _collect(
            snap: UISnapshot, viewport_idx: int
        ) -> tuple[list[str], dict[tuple[str, str], int]]:
            pos_map: dict[tuple[str, str], int] = {}
            new_items: list[str] = []
            for el in snap.elements:
                name = (el.name or "").strip()
                if not name:
                    continue
                sig = (el.role, name)
                if sig not in pos_map:
                    pos_map[sig] = int(el.bbox.top)
                if sig in seen_keys:
                    continue
                seen_keys.add(sig)
                new_items.append(f'{el.role}:"{name[:90]}"')
                if el.role in interactive_roles and len(interactive_controls) < 80:
                    interactive_controls.append(
                        {
                            "role": el.role,
                            "name": name[:90],
                            "viewport": viewport_idx,
                        }
                    )
            if new_items:
                sections.append({"viewport": viewport_idx, "new_items": new_items[:45]})
            return new_items, pos_map

        def _did_viewport_move(
            prev_m: dict[tuple[str, str], int], cur_m: dict[tuple[str, str], int]
        ) -> bool:
            if set(prev_m) != set(cur_m):
                return True
            return any(abs(cur_m[k] - prev_m[k]) >= 10 for k in cur_m)

        def _is_only_sticky_chrome(
            cur_m: dict[tuple[str, str], int], init_m: dict[tuple[str, str], int]
        ) -> bool:
            if not cur_m or len(cur_m) >= len(init_m):
                return False
            return all(k in init_m and abs(cur_m[k] - init_m[k]) <= 8 for k in cur_m)

        scrolls_performed = 0
        effective_down_scrolls = 0
        returned = False
        cur_snap = self._capture_snapshot_internal(target_win)
        self._last_snapshot = cur_snap
        page_url = cur_snap.page_url
        _new0, initial_pos_map = _collect(cur_snap, 0)
        prev_pos_map = initial_pos_map

        try:
            stale_scrolls = 0
            unchanged_streak = 0
            for idx in range(1, clamped_scrolls + 1):
                if self.policy.is_killed or self.policy.is_paused:
                    break
                res, post_snap = self.executor.run_batch(
                    steps=[
                        ActionStep(
                            action=ActionType.SCROLL,
                            x=cx,
                            y=cy,
                            scroll_delta=step_delta,
                            wait_ms=310,
                        )
                    ],
                    initial_snapshot=cur_snap,
                    stop_on_failure=True,
                    skip_post_snapshot=False,
                )
                if not res.success:
                    break
                scrolls_performed += 1
                if post_snap is None:
                    post_snap = self._capture_snapshot_internal(target_win)
                cur_snap = post_snap
                if not page_url and cur_snap.page_url:
                    page_url = cur_snap.page_url
                new_items, cur_pos_map = _collect(cur_snap, idx)

                only_sticky = _is_only_sticky_chrome(cur_pos_map, initial_pos_map)
                moved = _did_viewport_move(prev_pos_map, cur_pos_map)

                if not moved and not only_sticky:
                    unchanged_streak += 1
                    # If UIA tree didn't move at all, wait briefly once in case browser smooth-scroll
                    # accessibility flush lagged; if still unchanged, we hit true bottom of page!
                    if unchanged_streak == 1:
                        time.sleep(0.12)
                        recheck_snap = self._capture_snapshot_internal(target_win)
                        re_new, re_pos_map = _collect(recheck_snap, idx)
                        if _did_viewport_move(prev_pos_map, re_pos_map):
                            cur_snap = recheck_snap
                            cur_pos_map = re_pos_map
                            new_items.extend(re_new)
                            unchanged_streak = 0
                            moved = True
                    if not moved:
                        break
                else:
                    unchanged_streak = 0
                effective_down_scrolls += 1

                if not new_items and not only_sticky:
                    stale_scrolls += 1
                    if stale_scrolls >= 4:
                        break
                elif new_items:
                    stale_scrolls = 0
                prev_pos_map = cur_pos_map

            if return_to_top and scrolls_performed > 0 and not self.policy.is_killed and not self.policy.is_paused:
                up_count = max(1, effective_down_scrolls)
                up_steps = [
                    ActionStep(
                        action=ActionType.SCROLL,
                        x=cx,
                        y=cy,
                        scroll_delta=abs(step_delta),
                        wait_ms=95,
                    )
                    for _ in range(up_count)
                ]
                up_res, top_snap = self.executor.run_batch(
                    steps=up_steps,
                    initial_snapshot=cur_snap,
                    stop_on_failure=False,
                    skip_post_snapshot=False,
                )
                returned = bool(up_res.success)
                if top_snap is not None:
                    cur_snap = top_snap

                # Guarantee deterministic return to exact scrollY == 0 (checking actual Y positions!):
                top_pos_map: dict[tuple[str, str], int] = {}
                for el in cur_snap.elements:
                    nm = (el.name or "").strip()
                    if nm and (el.role, nm) not in top_pos_map:
                        top_pos_map[(el.role, nm)] = int(el.bbox.top)

                at_true_top = (
                    set(top_pos_map) == set(initial_pos_map)
                    and all(abs(top_pos_map[k] - initial_pos_map[k]) <= 12 for k in top_pos_map)
                )
                if initial_pos_map and not at_true_top and is_browser_process(target_win.process_name):
                    home_res, home_snap = self.executor.run_batch(
                        steps=[
                            ActionStep(
                                action=ActionType.HOTKEY,
                                keys=["ctrl", "home"],
                                wait_ms=280,
                            )
                        ],
                        initial_snapshot=cur_snap,
                        stop_on_failure=False,
                        skip_post_snapshot=False,
                    )
                    if home_res.success and home_snap is not None:
                        cur_snap = home_snap
                        returned = True
        finally:
            self.ipc.broadcast({"type": "task_state", "running": False})

        self._last_snapshot = cur_snap
        self.memory.record_snapshot(cur_snap)
        self.memory.record_step(
            f"Teach Mode full-page scan: {len(sections)} section(s), {len(seen_keys)} items across {scrolls_performed} scroll(s)"
        )

        page_summary: dict[str, Any] | None = None
        if page_url:
            bg = _fetch_page_summary_impl(page_url)
            if bg.get("ok"):
                page_summary = bg

        return {
            "ok": True,
            "mode": self.policy.mode.value,
            "window_title": target_win.title,
            "process_name": target_win.process_name,
            "page_url": page_url,
            "scrolls_performed": scrolls_performed,
            "returned_to_top": returned,
            "total_unique_items": len(seen_keys),
            "sections": sections,
            "interactive_controls": interactive_controls,
            "page_summary": page_summary,
            "top_ui_tree_compact": cur_snap.to_compact_text(self.config.max_ui_elements),
            "rolling_summary": self.memory.build_summary(allow_llm_refresh=False).summary_text,
        }

    def clear_teach_overlay(self) -> dict[str, Any]:
        """Clear Teach Mode guidance from the Floating Bar card."""
        self.ipc.broadcast({"type": "clear_teach_overlay"})
        return {"cleared": True}

    def send_bar_reply(self, message: str) -> dict[str, Any]:
        """Display a concise reply/status card directly beneath the Floating Bar and release task input lock."""
        self._touch_mcp_activity()
        self.input_locker.release_task_lock()
        self.ipc.broadcast({"type": "task_state", "running": False})
        self.ipc.broadcast({"type": "show_reply", "message": message})
        self.memory.record_step(f"Replied on bar: {message[:80]}")
        return {"sent": True}

    def run_action_batch(
        self,
        actions: list[dict[str, Any]],
        stop_on_failure: bool = True,
        save_as_skill: str = "",
        skip_post_snapshot: bool = False,
    ) -> dict[str, Any]:
        """Execute 1-50 real-time visible mouse/keyboard actions across the entire screen (ACT mode).
        Holds continuous physical input lock across multi-batch tasks until `send_bar_reply()`,
        `wait_for_bar_prompt()`, `end_session()`, `Ctrl+Alt+Esc` (Pause & Redirect), or watchdog."""
        parsed_steps = [ActionStep(**a) for a in actions]
        # Auto-clear any stale Teach Mode arrow/ring before scrolling, clicking, or switching windows
        # so old arrows NEVER hover over shifted page content!
        if any(
            s.action.value in ("scroll", "click", "double_click", "focus", "hotkey")
            for s in parsed_steps
        ):
            self.ipc.broadcast({"type": "clear_teach_overlay"})
        if self.policy.mode == SessionMode.ACT and not self.policy.is_killed and not self.policy.is_paused:
            self.input_locker.acquire_task_lock()
        self.ipc.broadcast({"type": "task_state", "running": True})
        result, post_snap = self.executor.run_batch(
            steps=parsed_steps,
            initial_snapshot=self._last_snapshot,
            stop_on_failure=stop_on_failure,
            skip_post_snapshot=skip_post_snapshot,
        )
        # If batch was paused (Ctrl+Alt+Esc) or blocked on confirmation/kill-switch, unlock immediately!
        if self.policy.is_killed or self.policy.is_paused or (
            result.aborted_reason
            and any(
                kw in result.aborted_reason.lower()
                for kw in ("restricted", "confirm", "revoke", "kill", "emergency", "blocked", "paused")
            )
        ):
            self.input_locker.release_task_lock()
            self.ipc.broadcast({"type": "task_state", "running": False})
        if post_snap is not None:
            self._last_snapshot = post_snap
            self.memory.record_snapshot(post_snap)

        if result.success and save_as_skill.strip():
            self.skill_cache.save_skill(save_as_skill, parsed_steps)

        self.memory.record_batch_result(result)
        # Never spawn CPU Ollama summarization during active batches (avoids typing stutter)
        summary = self.memory.build_summary(allow_llm_refresh=False)
        result.rolling_summary = summary.summary_text
        payload = result.model_dump()
        # Compact repetitive OK outcomes so 50-step batches don't bloat LLM context (~95% fewer tokens)
        if result.success:
            payload["outcomes"] = [
                o
                for o in payload["outcomes"]
                if o.get("status") != "ok"
                or o.get("diff_score") is not None
                or "Auto-relocated" in (o.get("detail") or "")
            ]
        return payload

    def capture_screen(
        self,
        full_screen: bool = False,
        max_width: int = 1024,
        quality: int = 68,
    ) -> dict[str, Any]:
        """Hybrid on-demand compressed JPEG screenshot (ONLY call when UIA is sparse, visual
        verification is needed, or a pre-click occlusion/popup aborted a batch)."""
        self._touch_mcp_activity()
        if self.input_locker.is_task_locked:
            self.input_locker.heartbeat()
        target_win = self._resolve_active_window()
        perm = self.policy.check_perception_allowed(target_window=target_win)
        if not perm.allowed:
            return {
                "allowed": False,
                "ask_user_first": perm.ask_user_first,
                "reason": perm.reason,
            }

        rect = (
            get_virtual_screen_rect()
            if (full_screen or target_win is None)
            else target_win.rect
        )
        b64, w, h, ms = capture_compact_jpeg_base64(
            rect=rect, max_width=max_width, quality=quality
        )
        self.memory.record_step(f"Captured on-demand screenshot ({w}x{h} JPEG in {ms:.0f}ms)")
        return {
            "allowed": True,
            "mime_type": "image/jpeg",
            "width": w,
            "height": h,
            "capture_ms": ms,
            "region_rect": rect.to_compact(),
            "active_window": target_win.title if target_win else "Desktop",
            "image_base64": b64,
        }

    def analyze_screen_local(
        self,
        question: str,
        full_screen: bool = False,
        max_width: int = 1024,
    ) -> dict[str, Any]:
        """Run fast local GPU vision analysis (qwen2.5vl:3b / moondream / gemma3:4b) returning
        compact text (0 cloud vision tokens). Auto-disabled on CPU-only PCs."""
        if self.input_locker.is_task_locked:
            self.input_locker.heartbeat()
        target_win = self._resolve_active_window()
        perm = self.policy.check_perception_allowed(target_window=target_win)
        if not perm.allowed:
            return {
                "allowed": False,
                "ask_user_first": perm.ask_user_first,
                "reason": perm.reason,
            }
        rect = (
            get_virtual_screen_rect()
            if (full_screen or target_win is None)
            else target_win.rect
        )
        res = self.vision_analyzer.analyze_region(rect=rect, question=question, max_width=max_width)
        if res.get("success"):
            self.memory.record_step(f"Local GPU vision ({res.get('model')}): {question[:60]}")
        return {"allowed": True, **res}

    def locate_visual_element(
        self,
        description: str,
        full_screen: bool = False,
        max_width: int = 1024,
    ) -> dict[str, Any]:
        """Use local GPU VLM to locate a visual icon/button on canvas/non-UIA apps and return (x, y)."""
        if self.input_locker.is_task_locked:
            self.input_locker.heartbeat()
        target_win = self._resolve_active_window()
        perm = self.policy.check_perception_allowed(target_window=target_win)
        if not perm.allowed:
            return {
                "allowed": False,
                "ask_user_first": perm.ask_user_first,
                "reason": perm.reason,
            }
        rect = (
            get_virtual_screen_rect()
            if (full_screen or target_win is None)
            else target_win.rect
        )
        return {"allowed": True, **self.vision_analyzer.locate_element(rect, description, max_width)}


# --- FastMCP Server Registration ---

mcp = FastMCP(
    "glideX",
    instructions=(
        "STRICT OPT-IN CONNECTOR POLICY: ONLY invoke glideX tools when the user EXPLICITLY "
        "mentions glideX / this connector / Teach Mode / Act Mode / the floating orb. "
        "NEVER auto-invoke glideX silently on unrelated prompts.\n\n"
        "PERSISTENT CONNECTION RULE (CRITICAL):\n"
        "- Once `start_session` is initiated, KEEP glideX CONNECTED until the user explicitly "
        "asks to disconnect (`disconnect`, `stop glideX`, `end session`) or closes the orb.\n"
        "- Whenever the user says `disconnect`, `stop`, `close glideX`, or `end session` in chat "
        "OR in the orb, ALWAYS call `end_session()` immediately so the floating orb closes and "
        "disappears cleanly from the screen.\n"
        "- After finishing each user task (or right after `start_session` if no task was given yet), "
        "call `wait_for_bar_prompt(timeout_seconds=45)` so commands typed into the bottom-right "
        "circular orb go directly to YOU (the frontier AI agent) instead of a tiny local fallback.\n"
        "- If `wait_for_bar_prompt` returns `disconnected: false, received: false` (timeout), call "
        "`wait_for_bar_prompt(timeout_seconds=45)` again to remain connected (45s stays safely under "
        "every MCP client's 60s tool timeout). Stop ONLY when `disconnected: true`.\n\n"
        "REAL-TIME ON-SCREEN CONTROL RULES (CRITICAL):\n"
        "1. NO BACKGROUND SHELL COMMANDS: Once glideX is active, perform ALL actions VISIBLY "
        "ON SCREEN using real mouse & keyboard via `run_action_batch`. To open any app, press "
        "the Windows key (`hotkey` with `['win']`), `type_text` the app name, and press `['enter']` "
        "— OR click taskbar/Start/desktop icons visibly on screen. NEVER use shell commands "
        "(powershell, Start-Process, cmd, etc.) to launch apps or do tasks in the background.\n"
        "2. OPEN DESKTOP ACCESS: No per-window approval step is required. You can freely navigate "
        "everywhere on the screen, switch windows, and open apps immediately.\n"
        "3. BANKING & WHATSAPP PROTECTION: ONLY stop and ask the user for explicit confirmation "
        "before viewing or interacting with Banking/finance/payment screens or WhatsApp.\n"
        "4. SPEED & TOKEN EFFICIENCY: Always batch multiple sequential actions into a single "
        "`run_action_batch` call and rely on the compact rolling summary + pruned UI tree.\n"
        "5. HYBRID VISION & ON-DEMAND SCREENSHOTS: Do NOT call `capture_screen()` on every step. "
        "If `gpu_vision.available` is true (GPU PC), prefer `analyze_screen_local()` or "
        "`locate_visual_element()` first (0 cloud vision tokens, ~180-450ms locally). On CPU-only "
        "PCs, ONLY call `capture_screen()` when UIA has <3 elements, a visual question is asked, "
        "or a pre-click occlusion/popup aborts a batch.\n"
        "6. DEEP INTERACTIVE TEACH MODE (WEBSITES & SOFTWARE): When teaching or analyzing:\n"
        "   - SMART MODE HINT: If `mode_suggestion` is present (user asked a Teach/Analyze prompt while in ACT mode), briefly remind them to switch to TEACH mode for deeper full-page analysis & guided tech-purple pointer arrows.\n"
        "   - USER-CONTROLLED MODE LOCK (CRITICAL): When the user submits a prompt in TEACH mode (`mode == 'teach'`), CONTINUE working in TEACH mode for that prompt and all follow-ups. NEVER switch to ACT mode or call `start_session(mode='act')` on your own — ONLY change mode when the user explicitly switches it themselves.\n"
        "   - DEEP THINKING & FULL-PAGE INSPECTION (CRITICAL): Think deeply and act as an expert product guide — don't just read button labels aloud! Always call `scan_page_for_teach()` first (and use the auto-attached `teach_context`) so glideX visibly scrolls through the entire page top-to-bottom, inspects every section/button/form/feature, and returns to the top. Synthesize WHAT the site/app is for, HOW the workflow works end-to-end, WHY key options/presets matter, technical/privacy details, and practical pro-tips.\n"
        "   - NEVER mention unrelated browser extensions, bookmarks, or browser toolbar chrome — focus ONLY on the website/app content itself.\n"
        "   - You CAN also scroll (`scroll`) and safely click (`click`) live on screen via `run_action_batch` in Teach Mode to explore tabs/menus/sections, and take on-demand `capture_screen()` when visual layout helps.\n"
        "   - Pass `element_id` (or `target_name` for below-the-fold controls — glideX auto-scrolls to them on Prev/Next!) + a clear, insightful `instruction` for each step in `show_teach_overlay(steps=[...])` so the tech-purple animated pointer arrow points directly at each control.\n"
        "7. 100% LIVE ON-SCREEN EXECUTION ONLY: NEVER create Excel sheets, Word documents, "
        "organize/move files, or perform ANY user task silently in the background with scripts, "
        "Python libraries, or shell commands. ALWAYS open the real Windows app visibly on screen "
        "(Microsoft Excel, Microsoft Word, File Explorer, Edge/Chrome, etc.) via `run_action_batch` "
        "and perform every single step visibly with mouse & keyboard so the user watches everything "
        "happen live on screen (with physical user input locked during execution and Ctrl+Alt+Esc "
        "always active for Pause & Redirect).\n"
        "8. NO BLIND DUPLICATE CREATES (FILE EXPLORER & OFFICE): In File Explorer, after navigating "
        "with Ctrl+L -> path -> Enter, click inside the file list pane before pressing Ctrl+Shift+N "
        "(New Folder). Never repeat a create / Ctrl+Shift+N / Save action just because the new item "
        "did not appear in the top-80 UIA list — verify by name first using "
        "`checkpoint='element_present'` + `checkpoint_value='<name>'` (whole-window FindFirst)."
    ),
)

_controller = GlideSessionController()


@mcp.tool()
def start_session(
    mode: str = "act",
    goal: str = "",
    include_initial_state: bool = True,
) -> dict[str, Any]:
    """Start glideX in 'act' (default: real-time full-screen control) or 'teach' mode.
    Returns live initial_state (UI tree + open windows) in 1 single turn to eliminate extra
    round-trips. EXPLICIT OPT-IN ONLY: call ONLY when the user mentions glideX / this connector."""
    return _controller.start_session(
        mode=mode, goal=goal, include_initial_state=include_initial_state
    )


@mcp.tool()
def end_session() -> dict[str, Any]:
    """End the session and close the Floating Bar."""
    return _controller.end_session()


@mcp.tool()
def list_available_windows() -> dict[str, Any]:
    """List open desktop windows and screen dimensions so you can navigate anywhere on screen."""
    return _controller.list_windows()


@mcp.tool()
def approve_window(hwnd: int, allow_restricted: bool = False) -> dict[str, Any]:
    """Focus a specific window by hwnd (optional — not required for desktop access).
    Set allow_restricted=True ONLY after the user explicitly consents to Banking or WhatsApp."""
    return _controller.approve_window(hwnd=hwnd, allow_restricted=allow_restricted)


@mcp.tool()
def revoke_window() -> dict[str, Any]:
    """Clear focused window preference and reset any restricted-window confirmations."""
    return _controller.revoke_window()


@mcp.tool()
def get_session_state(
    include_ui_tree: bool = True,
    target_hwnd: int | None = None,
) -> dict[str, Any]:
    """Inspect the current active on-screen window (or target_hwnd) immediately — no manual
    approval required. Returns compact UI tree, open windows list, screen dimensions, and rolling summary."""
    return _controller.get_session_state(include_ui_tree=include_ui_tree, target_hwnd=target_hwnd)


@mcp.tool()
async def wait_for_bar_prompt(timeout_seconds: float = 45.0) -> dict[str, Any]:
    """Stay connected and listen for the next command typed in the glideX circular orb (default 45s,
    safe for all MCP clients including Claude Desktop, Cursor, Windsurf, VS Code, and Antigravity).
    If `disconnected` is False and `received` is False, call again to stay connected until the user
    explicitly says disconnect / stop glideX or closes the orb. Automatically closes the orb if
    the user forcibly stops agent execution."""
    return await _controller.wait_for_bar_prompt_async(timeout_seconds=timeout_seconds)


@mcp.tool()
def show_teach_overlay(
    steps: list[dict[str, Any]],
    reply_message: str = "",
) -> dict[str, Any]:
    """Show scrollable numbered Teach Mode steps in the Floating Bar AND sleek 60 FPS animated
    click-through pointer arrows pointing directly at each step's button on screen.
    Pass `element_id` (from get_session_state) or `x`, `y` on each step to animate the arrow."""
    return _controller.show_teach_overlay(steps=steps, reply_message=reply_message)


@mcp.tool()
def fetch_page_summary(url: str = "") -> dict[str, Any]:
    """Analyze the currently open browser webpage (or explicit public URL) in the background
    (~300ms, zero API) returning title, description, headings, key links, and summary excerpt
    for Teach Mode. Automatically blocks Banking/Payments, WhatsApp, and private/local IPs."""
    return _controller.fetch_page_summary(url=url)


@mcp.tool()
async def scan_page_for_teach(
    max_scrolls: int = 8,
    scroll_delta: int = -6,
    return_to_top: bool = True,
) -> dict[str, Any]:
    """Full-page Teach Mode inspection: visibly scroll through the active website or scrollable
    app from top to bottom (stopping automatically at the bottom), collect and deduplicate every
    section, heading, text block, and interactive button/control across all viewports, optionally
    scroll back to the top, and combine with background page summary so you can give a complete,
    detailed Teach Mode walkthrough."""
    _controller._begin_mcp_call()
    try:
        return await asyncio.to_thread(
            _controller.scan_page_for_teach,
            max_scrolls=max_scrolls,
            scroll_delta=scroll_delta,
            return_to_top=return_to_top,
        )
    except asyncio.CancelledError:
        _controller.policy.trigger_kill_switch("Agent execution cancelled by user")
        _controller.end_session()
        raise
    finally:
        _controller._end_mcp_call()


@mcp.tool()
def clear_teach_overlay() -> dict[str, Any]:
    """Clear Teach Mode guidance from the Floating Bar card."""
    return _controller.clear_teach_overlay()


@mcp.tool()
def send_bar_reply(message: str) -> dict[str, Any]:
    """Show a concise status or reply card directly beneath the Floating Bar."""
    return _controller.send_bar_reply(message=message)


@mcp.tool()
async def run_action_batch(
    actions: list[dict[str, Any]],
    stop_on_failure: bool = True,
    save_as_skill: str = "",
    skip_post_snapshot: bool = False,
) -> dict[str, Any]:
    """Execute 1-50 real-time visible mouse & keyboard actions anywhere on screen.
    In ACT mode all actions are available; in TEACH mode safe exploration actions (`scroll`,
    `click`, `move`, `focus`, `wait`) are natively allowed while typing/hotkeys stay blocked.
    Always use real visible typing (`type_text`, NOT silent background scripts) so the user can
    watch and press Ctrl+Alt+Esc anytime to pause & redirect mid-task.
    `type_text` supports `\\t` (Tab), `\\n` (Enter), and inline key tokens like `{tab}`, `{enter}`,
    `{f2}`, `{ctrl+b}`, `{alt+f1}` — pack full table rows or formatted lines into 1 `type_text`
    step instead of splitting every cell/key into separate JSON objects!
    Example: `[{"action":"hotkey","keys":["win"]},{"action":"type_text","text":"Excel{enter}","checkpoint":"window_changed","checkpoint_value":"excel","wait_ms":3500}]`.
    Set skip_post_snapshot=True on intermediate batches to shave ~200-700ms per batch.
    Actions: move, click, double_click, right_click, type_text, hotkey (e.g. ['win'], ['enter'],
    ['ctrl','l']), scroll, focus, wait. Optionally pass save_as_skill='...' to cache macros."""
    _controller._begin_mcp_call()
    try:
        return await asyncio.to_thread(
            _controller.run_action_batch,
            actions=actions,
            stop_on_failure=stop_on_failure,
            save_as_skill=save_as_skill,
            skip_post_snapshot=skip_post_snapshot,
        )
    except asyncio.CancelledError:
        _controller.policy.trigger_kill_switch("Agent execution cancelled by user")
        _controller.end_session()
        raise
    finally:
        _controller._end_mcp_call()


@mcp.tool()
def get_rolling_summary() -> dict[str, Any]:
    """Return the current compressed rolling state summary and its estimated token count."""
    return _controller.memory.build_summary().model_dump()


@mcp.tool()
def capture_screen(
    full_screen: bool = False,
    max_width: int = 1024,
) -> list[Any]:
    """Hybrid on-demand compressed JPEG screenshot (~350-500 vision tokens).
    Do NOT call on every step — ONLY use when UIA has <3 controls (canvas/PDF/custom UI),
    the user asks a visual question, or a pre-click occlusion/popup aborted a batch."""
    res = _controller.capture_screen(full_screen=full_screen, max_width=max_width)
    if not res.get("allowed"):
        return [res]
    try:
        from mcp.types import ImageContent, TextContent

        meta = {k: v for k, v in res.items() if k != "image_base64"}
        return [
            TextContent(type="text", text=str(meta)),
            ImageContent(type="image", data=res["image_base64"], mimeType="image/jpeg"),
        ]
    except Exception:
        return [res]


@mcp.tool()
def analyze_screen_local(
    question: str,
    full_screen: bool = False,
    max_width: int = 1024,
) -> dict[str, Any]:
    """Analyze the current screen locally on GPU via Ollama vision (qwen2.5vl:3b / moondream /
    gemma3:4b) and return a compact ~100-token text answer (0 cloud vision tokens).
    Automatically reports unavailable on CPU-only PCs so you can fall back to capture_screen()."""
    return _controller.analyze_screen_local(
        question=question, full_screen=full_screen, max_width=max_width
    )


@mcp.tool()
def locate_visual_element(
    description: str,
    full_screen: bool = False,
    max_width: int = 1024,
) -> dict[str, Any]:
    """Ground a visual icon/button on canvas or non-UIA apps using local GPU vision (qwen2.5vl:3b /
    moondream / gemma3:4b) and return exact OS screen (x, y) coordinates ready for run_action_batch."""
    return _controller.locate_visual_element(
        description=description, full_screen=full_screen, max_width=max_width
    )


def main() -> None:
    def _cleanup(*_args: Any) -> None:
        try:
            _controller.end_session()
        except Exception:
            pass

    atexit.register(_cleanup)
    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, lambda _s, _f: (_cleanup(), sys.exit(0)))
            except Exception:
                pass
    try:
        mcp.run(transport="stdio")
    finally:
        _cleanup()


if __name__ == "__main__":
    main()
