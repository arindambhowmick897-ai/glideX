"""Rolling state summarizer with zero-latency hot path + async background local LLM.

Hot-path latency: ~0.03 ms (NEVER blocks tool calls waiting 2+ seconds on CPU Ollama).
When Ollama is enabled and history grows, a background daemon thread refreshes a
compressed summary asynchronously so the next step gets it with zero wait.
"""

from __future__ import annotations

import math
import threading
import time

from glide_mcp.config import GlideConfig
from glide_mcp.memory.local_llm import LocalLLMBackend, create_local_llm
from glide_mcp.models import BatchResult, RollingSummary, SessionMode, UISnapshot


def estimate_tokens(text: str) -> int:
    """Estimate token count using tiktoken if available, else calibrated 4-char heuristic."""
    if not text:
        return 0
    try:
        import tiktoken

        enc = tiktoken.get_encoding("cl100k_base")
        return len(enc.encode(text))
    except Exception:
        return max(1, math.ceil(len(text) / 4.0))


class RollingStateMemory:
    """Compresses desktop session history into a tiny rolling summary with zero hot-path lag."""

    def __init__(
        self,
        config: GlideConfig | None = None,
        llm_backend: LocalLLMBackend | None = None,
        async_llm: bool = False,
    ) -> None:
        self.config = config or GlideConfig()
        self.llm: LocalLLMBackend = llm_backend or create_local_llm(self.config)
        self.async_llm = async_llm
        self.goal: str = ""
        self.mode: SessionMode = SessionMode.ACT
        self.attached_window: str | None = None
        self.completed_steps: list[str] = []
        self.last_observation: str = "Session initialized."
        self.pending_prompt: str | None = None
        self._last_element_names: set[str] = set()

        # Async background summary cache (so CPU Ollama never adds 2s lag to live actions)
        self._lock = threading.Lock()
        self._cached_llm_summary: str | None = None
        self._cached_llm_source_len: int = 0
        self._llm_busy: bool = False

    def reset(self, mode: SessionMode = SessionMode.ACT, goal: str = "") -> None:
        self.goal = goal
        self.mode = mode
        self.attached_window = None
        self.completed_steps.clear()
        self.last_observation = "Session started."
        self.pending_prompt = None
        self._last_element_names.clear()
        with self._lock:
            self._cached_llm_summary = None
            self._cached_llm_source_len = 0

    def set_window(self, title: str | None) -> None:
        self.attached_window = title
        if title:
            self.record_step(f"Active window: '{title}'")
        else:
            self.record_step("Cleared window focus")

    def set_prompt(self, prompt: str) -> None:
        self.pending_prompt = prompt.strip()
        self.goal = self.pending_prompt

    def record_step(self, text: str) -> None:
        clean = " ".join(text.strip().split())
        if not clean:
            return
        self.completed_steps.append(clean[:140])
        max_hist = max(3, self.config.max_summary_history)
        if len(self.completed_steps) > max_hist:
            dropped = len(self.completed_steps) - max_hist
            kept = self.completed_steps[-max_hist:]
            if kept and kept[0].startswith("[Earlier:"):
                self.completed_steps = kept
            else:
                self.completed_steps = [f"[Earlier: {dropped} step(s) completed]"] + kept[-(max_hist - 1) :]

    def record_batch_result(self, result: BatchResult) -> None:
        ok_count = sum(1 for o in result.outcomes if o.status == "ok")
        summary_entry = (
            f"Batch {ok_count}/{result.steps_total} steps OK in {result.total_duration_ms:.0f}ms"
        )
        if result.aborted_reason:
            summary_entry += f" (stopped: {result.aborted_reason[:80]})"
        self.record_step(summary_entry)
        self.last_observation = summary_entry

    def record_snapshot(self, snapshot: UISnapshot) -> None:
        current_names = {f"{e.role}:{e.name}" for e in snapshot.elements if e.name}
        added = sorted(current_names - self._last_element_names)
        removed = sorted(self._last_element_names - current_names)
        self._last_element_names = current_names

        if added or removed:
            add_preview = ", ".join(added[:4])
            rem_preview = ", ".join(removed[:3])
            parts = []
            if added:
                parts.append(f"+{len(added)} UI items ({add_preview})")
            if removed:
                parts.append(f"-{len(removed)} UI items ({rem_preview})")
            self.last_observation = (
                f"Window '{snapshot.window.title}': {len(snapshot.elements)} interactive items; "
                + "; ".join(parts)
            )
        else:
            self.last_observation = (
                f"Window '{snapshot.window.title}': {len(snapshot.elements)} interactive items (unchanged)"
            )

    def _build_deterministic_summary(self) -> str:
        goal_clean = (self.goal or "Ready for user command").strip()
        if len(goal_clean) > 140:
            goal_clean = goal_clean[:137].rstrip() + "..."
        lines = [
            f"MODE: {self.mode.value.upper()} | WINDOW: {self.attached_window or 'DESKTOP'}",
            f"GOAL: {goal_clean}",
        ]
        # Avoid repeating the exact same prompt twice under both GOAL and USER_PROMPT
        if self.pending_prompt:
            prompt_clean = self.pending_prompt.strip()
            if prompt_clean != (self.goal or "").strip():
                if len(prompt_clean) > 140:
                    prompt_clean = prompt_clean[:137].rstrip() + "..."
                lines.append(f"USER_PROMPT: {prompt_clean}")
        if self.completed_steps:
            recent = self.completed_steps[-6:]
            lines.append("RECENT_STEPS: " + " -> ".join(recent))
        lines.append(f"CURRENT_STATE: {self.last_observation}")
        return "\n".join(lines)

    @staticmethod
    def _is_clean_llm_summary(text: str | None, source_len: int) -> bool:
        """Reject malformed, code-fenced, or mid-token truncated tiny-LLM summaries."""
        if not text:
            return False
        s = text.strip()
        if not s or "```" in s:
            return False
        if len(s) > source_len * 2 + 120:
            return False
        if s.endswith(("(", "[", "{", ":", ",", "-")):
            return False
        return True

    def _refresh_llm_background(self, det_text: str, step_count: int, max_tokens: int) -> None:
        try:
            llm_prompt = (
                "Compress this desktop session state into 3-5 short plain-text lines (no markdown "
                "or code fences) preserving MODE, WINDOW, GOAL, completed progress, and CURRENT_STATE. "
                "Do not invent facts.\n\n"
                f"{det_text}\n\nCompact summary:"
            )
            out = self.llm.summarize(llm_prompt, max_tokens=min(max_tokens, 160))
            if self._is_clean_llm_summary(out, len(det_text)):
                with self._lock:
                    self._cached_llm_summary = out
                    self._cached_llm_source_len = step_count
        finally:
            with self._lock:
                self._llm_busy = False

    def build_summary(self, max_tokens: int = 220, allow_llm_refresh: bool = True) -> RollingSummary:
        """Build a compact rolling state summary.

        In `async_llm=True` mode (used by the live MCP server), returns in <0.1ms
        without blocking on CPU Ollama, and only refreshes the Ollama summary in the
        background when idle (`allow_llm_refresh=True`) and history has grown (>=12 steps)
        so Ollama never competes for CPU during live typing.
        """
        t0 = time.perf_counter()
        det_text = self._build_deterministic_summary()
        final_text = det_text
        backend_used = "deterministic"

        if self.llm.name != "deterministic":
            if self.async_llm:
                step_count = len(self.completed_steps)
                with self._lock:
                    cached = self._cached_llm_summary
                    cached_len = self._cached_llm_source_len
                    busy = self._llm_busy
                    if allow_llm_refresh and step_count >= 12 and step_count != cached_len and not busy:
                        self._llm_busy = True
                        threading.Thread(
                            target=self._refresh_llm_background,
                            args=(det_text, step_count, max_tokens),
                            daemon=True,
                        ).start()
                if cached and abs(step_count - cached_len) <= 1:
                    final_text = cached
                    backend_used = f"{self.llm.name}(cached)"
                else:
                    backend_used = "deterministic(fast-path)"
            else:
                llm_prompt = (
                    "Compress this desktop session state into 3-5 short plain-text lines (no markdown "
                    "or code fences) preserving MODE, WINDOW, GOAL, completed progress, and CURRENT_STATE. "
                    "Do not invent facts.\n\n"
                    f"{det_text}\n\nCompact summary:"
                )
                llm_out = self.llm.summarize(llm_prompt, max_tokens=min(max_tokens, 180))
                if self._is_clean_llm_summary(llm_out, len(det_text)):
                    assert llm_out is not None
                    final_text = llm_out
                    backend_used = self.llm.name
                else:
                    backend_used = f"deterministic(fallback from {self.llm.name})"

        est = estimate_tokens(final_text)
        if est > max_tokens:
            char_budget = max_tokens * 4
            final_text = final_text[: max(40, char_budget - 3)].rstrip() + "..."
            est = estimate_tokens(final_text)

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return RollingSummary(
            goal=self.goal,
            mode=self.mode,
            attached_window=self.attached_window,
            completed_steps=list(self.completed_steps),
            last_observation=self.last_observation,
            pending_prompt=self.pending_prompt,
            summary_text=final_text,
            backend_used=backend_used,
            estimated_tokens=est,
            generation_ms=elapsed_ms,
        )
