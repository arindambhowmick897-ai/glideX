"""Speculative multi-step batch executor for real-time full-screen desktop control.

Executes multi-step desktop actions visibly on screen via native Win32 mouse & keyboard
(~15-60ms/step) inside a single MCP tool call, automatically checking for Banking/WhatsApp
restrictions, checkpoints, and emergency kill-switches before every step.
"""

from __future__ import annotations

import time
from typing import Callable

from PIL import Image

from glide_mcp.config import GlideConfig
from glide_mcp.executor.actions import InputDriver, Win32InputDriver
from glide_mcp.executor.input_lock import UserInputLocker
from glide_mcp.models import (
    ActionStep,
    ActionType,
    BatchResult,
    BoundingBox,
    CheckpointType,
    StepOutcome,
    UIElement,
    UISnapshot,
    WindowInfo,
)
from glide_mcp.perception.hittest import (
    HitTestResult,
    hit_test_point,
    is_element_match,
    relocate_element_in_window,
)
from glide_mcp.perception.screen import LiveScreenMonitor, capture_window_region, compute_frame_diff
from glide_mcp.perception.uia import extract_uia_snapshot
from glide_mcp.perception.windows import (
    get_cursor_position,
    get_foreground_window,
    get_virtual_screen_rect,
)
from glide_mcp.security import SecurityPolicyEngine


class BatchExecutor:
    def __init__(
        self,
        policy: SecurityPolicyEngine,
        config: GlideConfig | None = None,
        driver: InputDriver | None = None,
        snapshot_fn: Callable[[WindowInfo], UISnapshot] | None = None,
        capture_fn: Callable[[BoundingBox], tuple[Image.Image, float]] | None = None,
        cursor_fn: Callable[[], tuple[int, int]] | None = None,
        foreground_fn: Callable[[], WindowInfo | None] | None = None,
        hittest_fn: Callable[[int, int], HitTestResult] | None = None,
        relocate_fn: Callable[[int, str, str | None], BoundingBox | None] | None = None,
        screen_monitor: LiveScreenMonitor | None = None,
        input_locker: UserInputLocker | None = None,
    ) -> None:
        self.policy = policy
        self.config = config or policy.config
        self.driver: InputDriver = driver or Win32InputDriver()
        self._snapshot_fn = snapshot_fn or (
            lambda w: extract_uia_snapshot(
                w, max_depth=self.config.max_uia_depth, max_elements=self.config.max_ui_elements
            )
        )
        self._capture_fn = capture_fn or capture_window_region
        self._cursor_fn = cursor_fn or get_cursor_position
        self._foreground_fn = foreground_fn or (
            lambda: self.policy.approved_window or get_foreground_window(policy=self.policy)
        )
        self._hittest_fn = hittest_fn or (lambda x, y: hit_test_point(x, y, policy=self.policy))
        self._relocate_fn = relocate_fn or relocate_element_in_window
        self._screen_monitor = screen_monitor
        # Only lock real physical user input when using real Win32InputDriver & enabled in config
        should_lock = (
            self.config.lock_user_input_during_batch
            and isinstance(self.driver, Win32InputDriver)
        )
        self._input_locker = input_locker or UserInputLocker(
            enabled=should_lock,
            on_emergency_revoke=self.policy.trigger_kill_switch,
        )

    def _verify_and_relocate_click(
        self,
        el: UIElement | None,
        xy: tuple[int, int],
        expected_window: WindowInfo | None,
    ) -> tuple[tuple[int, int] | None, str]:
        """Pre-click occlusion & layout-shift guard (<5ms).

        Returns (final_xy_or_None, note_or_error).
        """
        if el is None or expected_window is None:
            return xy, ""

        hit = self._hittest_fn(xy[0], xy[1])
        # 1. Occlusion check: a notification toast or popup window slid over (x, y)
        if hit.root_hwnd and hit.root_hwnd != expected_window.hwnd:
            same_process_flyout = bool(
                hit.process_name
                and expected_window.process_name
                and hit.process_name.strip().lower() == expected_window.process_name.strip().lower()
            )
            # Allow our own Glide bar AND same-process dropdown/ribbon/brush flyout popups!
            if not same_process_flyout and not hit.window_title.startswith(
                ("glideX Floating Bar", "Glide MCP")
            ):
                return (
                    None,
                    f"Pre-click occlusion detected at {xy}: covered by "
                    f"'{hit.window_title or 'popup'}' ({hit.process_name or 'unknown'}) "
                    f"instead of '{expected_window.title}'. Call capture_screen() if needed.",
                )

        # 2. Layout-shift check: same window, but control name at (x, y) no longer matches
        if el.name and hit.element_name and not is_element_match(el.name, hit.element_name):
            new_bbox = self._relocate_fn(expected_window.hwnd, el.name, el.role)
            if new_bbox is None:
                return (
                    None,
                    f"Pre-click layout shift detected at {xy}: expected '{el.name}' "
                    f"but found '{hit.element_name}', and could not relocate '{el.name}'. "
                    "Call capture_screen() or get_session_state() to re-inspect.",
                )
            new_xy = new_bbox.center
            re_hit = self._hittest_fn(new_xy[0], new_xy[1])
            if re_hit.root_hwnd and re_hit.root_hwnd != expected_window.hwnd:
                return (
                    None,
                    f"Relocated '{el.name}' to {new_xy} is also occluded by "
                    f"'{re_hit.window_title or 'popup'}' ({re_hit.process_name}).",
                )
            return new_xy, f"Auto-relocated '{el.name}' from {xy} -> {new_xy}"

        return xy, ""

    def _resolve_target(
        self, step: ActionStep, element_map: dict[str, UIElement]
    ) -> tuple[UIElement | None, tuple[int, int] | None, str | None]:
        needs_coords = step.action in (
            ActionType.MOVE,
            ActionType.CLICK,
            ActionType.DOUBLE_CLICK,
            ActionType.RIGHT_CLICK,
            ActionType.SCROLL,
        )
        el: UIElement | None = None
        if step.element_id:
            el = element_map.get(step.element_id)
            if el is None:
                return None, None, f"Element '{step.element_id}' not found in current screen snapshot"
            return el, el.bbox.center, None

        if step.x is not None and step.y is not None:
            return None, (step.x, step.y), None

        if needs_coords:
            return None, None, f"Action '{step.action.value}' requires element_id or (x, y) coordinates"

        return None, None, None

    def run_batch(
        self,
        steps: list[ActionStep],
        initial_snapshot: UISnapshot | None = None,
        stop_on_failure: bool = True,
        skip_post_snapshot: bool = False,
    ) -> tuple[BatchResult, UISnapshot | None]:
        """Execute a batch of visible on-screen actions with policy & checkpoint verification."""
        t_batch = time.perf_counter()
        outcomes: list[StepOutcome] = []

        if not steps:
            return (
                BatchResult(
                    success=True,
                    steps_executed=0,
                    steps_total=0,
                    total_duration_ms=0.0,
                ),
                initial_snapshot,
            )

        active_win = self._foreground_fn()
        current_snapshot = initial_snapshot
        # Speed optimization: skip pre-batch UIA snapshot if no step needs element_id!
        needs_elements = any(s.element_id is not None for s in steps)
        if current_snapshot is None and needs_elements and active_win is not None:
            try:
                current_snapshot = self._snapshot_fn(active_win)
            except Exception:
                current_snapshot = None

        element_map = {el.id: el for el in (current_snapshot.elements if current_snapshot else [])}
        aborted_reason: str | None = None

        # Only run LiveScreenMonitor at 8 FPS if this batch actually uses UI_CHANGED checkpoints
        needs_live_diff = any(s.checkpoint == CheckpointType.UI_CHANGED for s in steps)
        if needs_live_diff and self._screen_monitor is not None and hasattr(self._screen_monitor, "set_active"):
            self._screen_monitor.set_active(True)
        last_live_win: WindowInfo | None = None
        prev_was_typing = False
        try:
          with self._input_locker.locked():
            for idx, step in enumerate(steps):
                t_step = time.perf_counter()
                el, xy, resolve_err = self._resolve_target(step, element_map)

                if resolve_err:
                    outcomes.append(
                        StepOutcome(
                            index=idx,
                            action=step.action,
                            status="failed",
                            duration_ms=round((time.perf_counter() - t_step) * 1000.0, 2),
                            detail=resolve_err,
                        )
                    )
                    if stop_on_failure:
                        aborted_reason = f"Step {idx} failed: {resolve_err}"
                        break
                    continue

                if prev_was_typing and step.action == ActionType.TYPE_TEXT and last_live_win is not None:
                    live_win = last_live_win
                else:
                    live_win = self._foreground_fn()
                    last_live_win = live_win
                prev_was_typing = step.action == ActionType.TYPE_TEXT
                cursor_xy = self._cursor_fn()
                decision = self.policy.check_action_allowed(
                    step=step,
                    target_element=el,
                    resolved_xy=xy,
                    cursor_xy=cursor_xy,
                    active_window=live_win,
                )
                if not decision.allowed:
                    outcomes.append(
                        StepOutcome(
                            index=idx,
                            action=step.action,
                            status="blocked",
                            duration_ms=round((time.perf_counter() - t_step) * 1000.0, 2),
                            detail=decision.reason,
                        )
                    )
                    aborted_reason = f"Step {idx} blocked: {decision.reason}"
                    break

                # Pre-click real-time occlusion & layout-shift verification (<5ms)
                relocate_note = ""
                if (
                    step.action in (ActionType.CLICK, ActionType.DOUBLE_CLICK, ActionType.RIGHT_CLICK)
                    and xy is not None
                    and el is not None
                ):
                    verified_xy, note = self._verify_and_relocate_click(
                        el=el,
                        xy=xy,
                        expected_window=current_snapshot.window if current_snapshot else live_win,
                    )
                    if verified_xy is None:
                        outcomes.append(
                            StepOutcome(
                                index=idx,
                                action=step.action,
                                status="aborted",
                                duration_ms=round((time.perf_counter() - t_step) * 1000.0, 2),
                                detail=note,
                            )
                        )
                        aborted_reason = f"Step {idx} aborted: {note}"
                        break
                    xy = verified_xy
                    relocate_note = note

                before_img: Image.Image | None = None
                before_hwnd = live_win.hwnd if live_win is not None else 0
                capture_rect = live_win.rect if live_win is not None else get_virtual_screen_rect()
                use_live_monitor = (
                    step.checkpoint == CheckpointType.UI_CHANGED
                    and self._screen_monitor is not None
                    and self._screen_monitor.is_running
                )
                if step.checkpoint == CheckpointType.UI_CHANGED and not use_live_monitor:
                    try:
                        before_img, _ = self._capture_fn(capture_rect)
                    except Exception:
                        before_img = None

                # Execute real-time visible OS mouse/keyboard action
                try:
                    if step.action == ActionType.MOVE and xy:
                        self.driver.move(xy[0], xy[1])
                    elif step.action == ActionType.CLICK and xy:
                        self.driver.click(xy[0], xy[1])
                    elif step.action == ActionType.DOUBLE_CLICK and xy:
                        self.driver.double_click(xy[0], xy[1])
                    elif step.action == ActionType.RIGHT_CLICK and xy:
                        self.driver.right_click(xy[0], xy[1])
                    elif step.action == ActionType.TYPE_TEXT:
                        if isinstance(self.driver, Win32InputDriver):
                            proc_low = (live_win.process_name or "").strip().lower() if live_win else ""
                            # WinUI 3 apps (modern Notepad, Settings) need 12ms pacing; classic Win32
                            # apps (Word, Excel, browsers) run cleanly at fast 5ms pacing!
                            is_winui = proc_low in (
                                "notepad.exe",
                                "applicationframehost.exe",
                                "systemsettings.exe",
                            )
                            delay_s = 0.012 if is_winui else 0.005
                            # Pause LiveScreenMonitor during typing so PIL never competes with WH_KEYBOARD_LL for the GIL
                            has_pause = self._screen_monitor is not None and hasattr(
                                self._screen_monitor, "set_paused"
                            )
                            if has_pause and self._screen_monitor is not None:
                                self._screen_monitor.set_paused(True)
                            try:
                                self.driver.type_text(
                                    step.text or "",
                                    should_abort=lambda: self.policy.is_killed or self.policy.is_paused,
                                    char_delay_s=delay_s,
                                    on_progress=self._input_locker.heartbeat,
                                )
                            finally:
                                if has_pause and self._screen_monitor is not None:
                                    self._screen_monitor.set_paused(False)
                        else:
                            self.driver.type_text(step.text or "")
                    elif step.action == ActionType.HOTKEY:
                        self.driver.hotkey(step.keys or [])
                    elif step.action == ActionType.SCROLL and xy:
                        self.driver.scroll(xy[0], xy[1], step.scroll_delta or -3)
                    elif step.action == ActionType.FOCUS:
                        target_hwnd = step.target_hwnd or (live_win.hwnd if live_win else 0)
                        if target_hwnd:
                            self.driver.focus(target_hwnd)
                    elif step.action == ActionType.WAIT:
                        pass
                except Exception as exc:
                    outcomes.append(
                        StepOutcome(
                            index=idx,
                            action=step.action,
                            status="failed",
                            duration_ms=round((time.perf_counter() - t_step) * 1000.0, 2),
                            detail=f"Execution error: {exc}",
                        )
                    )
                    if stop_on_failure:
                        aborted_reason = f"Step {idx} error: {exc}"
                        break
                    continue

                # Event-driven WINDOW_CHANGED wait: proceeds the millisecond the real target app opens
                # (ignores transient Start Menu / Search / empty-rect shell windows during app launch)
                if step.checkpoint == CheckpointType.WINDOW_CHANGED:
                    max_wait_s = max(0.15, (step.wait_ms or 1200) / 1000.0)
                    deadline = time.perf_counter() + max_wait_s
                    needle = (step.checkpoint_value or "").strip().lower()
                    transient_procs = (
                        "searchhost.exe",
                        "shellexperiencehost.exe",
                        "startmenuexperiencehost.exe",
                        "textinputhost.exe",
                    )
                    while time.perf_counter() < deadline:
                        if self.policy.is_killed or self.policy.is_paused:
                            break
                        now_win = self._foreground_fn()
                        if now_win is not None and now_win.hwnd != before_hwnd:
                            proc = (now_win.process_name or "").strip().lower()
                            title = (now_win.title or "").strip().lower()
                            is_empty_rect = now_win.rect.width <= 0 or now_win.rect.height <= 0
                            is_office_or_app_splash = title.startswith(
                                ("opening - ", "starting - ", "loading - ")
                            ) or (
                                proc in ("powerpnt.exe", "winword.exe", "excel.exe", "onenote.exe")
                                and now_win.rect.width < 600
                                and now_win.rect.height < 420
                            )
                            is_transient_shell = (
                                proc in transient_procs
                                or is_empty_rect
                                or is_office_or_app_splash
                                or (
                                    proc == "explorer.exe"
                                    and title in ("", "explorer.exe", "search", "program manager", "start")
                                )
                            )
                            if is_transient_shell:
                                time.sleep(0.025)
                                continue
                            if needle and needle not in title and needle not in proc:
                                time.sleep(0.025)
                                continue
                            time.sleep(0.15)
                            break
                        time.sleep(0.02)
                elif step.wait_ms > 0 and not use_live_monitor:
                    time.sleep(step.wait_ms / 1000.0)

                # Checkpoint verification
                diff_score: float | None = None
                checkpoint_ok = True
                base_detail = step.description or f"{step.action.value} completed"
                checkpoint_detail = f"{base_detail} ({relocate_note})" if relocate_note else base_detail

                if step.checkpoint == CheckpointType.UI_CHANGED:
                    if use_live_monitor and self._screen_monitor is not None:
                        diff_score = self._screen_monitor.wait_for_visual_change(
                            threshold=self.config.diff_threshold,
                            timeout_ms=max(250.0, float(step.wait_ms or 500)),
                        )
                        if diff_score < self.config.diff_threshold:
                            checkpoint_ok = False
                            checkpoint_detail = (
                                f"Checkpoint UI_CHANGED failed (live monitor): diff={diff_score:.4f} "
                                f"< threshold={self.config.diff_threshold:.4f}"
                            )
                    elif before_img is not None:
                        try:
                            after_img, _ = self._capture_fn(capture_rect)
                            diff_score, _ = compute_frame_diff(before_img, after_img)
                            if diff_score < self.config.diff_threshold:
                                checkpoint_ok = False
                                checkpoint_detail = (
                                    f"Checkpoint UI_CHANGED failed: diff={diff_score:.4f} "
                                    f"< threshold={self.config.diff_threshold:.4f}"
                                )
                        except Exception as exc:
                            checkpoint_ok = False
                            checkpoint_detail = f"Checkpoint UI_CHANGED capture failed: {exc}"

                elif step.checkpoint in (
                    CheckpointType.ELEMENT_PRESENT,
                    CheckpointType.TEXT_PRESENT,
                ):
                    refreshed_win = self._foreground_fn()
                    raw_needle = (step.checkpoint_value or "").strip()
                    needle = raw_needle.lower()
                    found = False
                    # 1. Fast whole-window FindFirst(Name=...) check (not capped at top 80 items!)
                    if (
                        step.checkpoint == CheckpointType.ELEMENT_PRESENT
                        and refreshed_win is not None
                        and raw_needle
                    ):
                        try:
                            found_bbox = self._relocate_fn(refreshed_win.hwnd, raw_needle, None)
                            if found_bbox is not None:
                                found = True
                        except Exception:
                            found = False
                    # 2. Fallback to snapshot scan (supports substring / value / element_id match)
                    if not found:
                        if refreshed_win is not None:
                            current_snapshot = self._snapshot_fn(refreshed_win)
                            element_map = {e.id: e for e in current_snapshot.elements}
                        found = any(
                            needle in (e.name or "").lower()
                            or needle in (e.value or "").lower()
                            or needle == e.id.lower()
                            for e in (current_snapshot.elements if current_snapshot else [])
                        )
                    if not found:
                        checkpoint_ok = False
                        checkpoint_detail = (
                            f"Checkpoint {step.checkpoint.value} failed: '{step.checkpoint_value}' not found"
                        )

                outcomes.append(
                    StepOutcome(
                        index=idx,
                        action=step.action,
                        status="ok" if checkpoint_ok else "failed",
                        duration_ms=round((time.perf_counter() - t_step) * 1000.0, 2),
                        detail=checkpoint_detail,
                        diff_score=diff_score,
                    )
                )

                if not checkpoint_ok and stop_on_failure:
                    aborted_reason = checkpoint_detail
                    break
        finally:
            if self._screen_monitor is not None and hasattr(self._screen_monitor, "set_active"):
                self._screen_monitor.set_active(False)

        # Refresh post-batch snapshot from whichever window is now active on screen
        post_snapshot = current_snapshot
        if not skip_post_snapshot and not self.policy.is_killed and not self.policy.is_paused:
            final_win = self._foreground_fn()
            if final_win is not None and self.policy.check_window_sensitivity(final_win).allowed:
                try:
                    post_snapshot = self._snapshot_fn(final_win)
                except Exception:
                    pass

        total_ms = round((time.perf_counter() - t_batch) * 1000.0, 2)
        success = aborted_reason is None and all(o.status == "ok" for o in outcomes)

        result = BatchResult(
            success=success,
            steps_executed=len(outcomes),
            steps_total=len(steps),
            total_duration_ms=total_ms,
            aborted_reason=aborted_reason,
            outcomes=outcomes,
            post_snapshot_compact=post_snapshot.to_compact_text(self.config.max_ui_elements)
            if post_snapshot
            else "",
        )
        return result, post_snapshot
