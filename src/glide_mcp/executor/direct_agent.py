"""Fast local on-screen command executor for Floating Bar prompts.

When a user types a command in the Floating Bar chat box and no remote MCP agent is
actively blocked inside `wait_for_bar_prompt()`, this module immediately executes the
command VISIBLY ON SCREEN via mouse & keyboard (`BatchExecutor`), NEVER via shell.

1. Deterministic fast-path (<50ms): open apps via Windows key + typing + Enter,
   click visible UI elements by name, type text, scroll, press hotkeys, switch tabs,
   or open URLs in the active browser.
2. Local Ollama fallback (for open-ended multi-step commands): asks local Ollama to
   emit a compact JSON action batch and runs it through BatchExecutor with full
   Banking/WhatsApp safety guards.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable

from glide_mcp.executor.batch import BatchExecutor
from glide_mcp.memory.local_llm import LocalLLMBackend
from glide_mcp.memory.skill_cache import LocalSkillCache
from glide_mcp.models import ActionStep, ActionType, BatchResult, CheckpointType, SessionMode, UISnapshot, WindowInfo
from glide_mcp.security import SecurityPolicyEngine


def _parse_fast_command(text: str, snapshot: UISnapshot | None) -> list[ActionStep] | None:
    """Parse common real-time desktop commands into an event-driven zero-LLM action batch."""
    raw = text.strip()
    low = raw.lower()

    # "open <app> and search/type <something>"
    m_open_search = re.match(
        r"^(?:open|launch|start)\s+([a-z0-9 ._-]+?)\s+(?:and|then)\s+(?:search(?:\s+for)?|go to|open)\s+(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if m_open_search:
        app_name = m_open_search.group(1).strip()
        query = m_open_search.group(2).strip()
        return [
            ActionStep(action=ActionType.HOTKEY, keys=["win"], wait_ms=140, description="Open Start Menu"),
            ActionStep(action=ActionType.TYPE_TEXT, text=app_name, wait_ms=140, description=f"Type {app_name}"),
            ActionStep(
                action=ActionType.HOTKEY,
                keys=["enter"],
                wait_ms=1500,
                checkpoint=CheckpointType.WINDOW_CHANGED,
                description=f"Launch {app_name}",
            ),
            ActionStep(action=ActionType.HOTKEY, keys=["ctrl", "l"], wait_ms=50, description="Focus address bar"),
            ActionStep(action=ActionType.TYPE_TEXT, text=query, wait_ms=40, description=f"Type {query}"),
            ActionStep(action=ActionType.HOTKEY, keys=["enter"], wait_ms=50, description="Submit search"),
        ]

    m_open_type = re.match(
        r"^(?:open|launch|start)\s+([a-z0-9 ._-]+?)\s+(?:and|then)\s+(?:type|write)\s+(.+)$",
        raw,
        flags=re.IGNORECASE,
    )
    if m_open_type:
        app_name = m_open_type.group(1).strip()
        content = m_open_type.group(2).strip()
        return [
            ActionStep(action=ActionType.HOTKEY, keys=["win"], wait_ms=140, description="Open Start Menu"),
            ActionStep(action=ActionType.TYPE_TEXT, text=app_name, wait_ms=140, description=f"Type {app_name}"),
            ActionStep(
                action=ActionType.HOTKEY,
                keys=["enter"],
                wait_ms=1500,
                checkpoint=CheckpointType.WINDOW_CHANGED,
                description=f"Launch {app_name}",
            ),
            ActionStep(action=ActionType.TYPE_TEXT, text=content, wait_ms=40, description="Type text on screen"),
        ]

    m_open = re.match(r"^(?:open|launch|start)\s+(.+)$", raw, flags=re.IGNORECASE)
    if m_open:
        target = m_open.group(1).strip().rstrip(".")
        if re.match(r"^(https?://|www\.|[a-z0-9-]+\.(com|org|net|io|dev|ai|in)\b)", target, flags=re.IGNORECASE):
            return [
                ActionStep(action=ActionType.HOTKEY, keys=["ctrl", "l"], wait_ms=50, description="Focus URL bar"),
                ActionStep(action=ActionType.TYPE_TEXT, text=target, wait_ms=40, description=f"Type {target}"),
                ActionStep(action=ActionType.HOTKEY, keys=["enter"], wait_ms=50, description="Navigate"),
            ]
        return [
            ActionStep(action=ActionType.HOTKEY, keys=["win"], wait_ms=140, description="Open Start Menu"),
            ActionStep(action=ActionType.TYPE_TEXT, text=target, wait_ms=140, description=f"Search {target}"),
            ActionStep(
                action=ActionType.HOTKEY,
                keys=["enter"],
                wait_ms=1200,
                checkpoint=CheckpointType.WINDOW_CHANGED,
                description=f"Open {target}",
            ),
        ]

    # "type <text>" / "write <text>"
    m_type = re.match(r"^(?:type|write)\s+(.+)$", raw, flags=re.IGNORECASE)
    if m_type:
        return [ActionStep(action=ActionType.TYPE_TEXT, text=m_type.group(1), wait_ms=60)]

    # "search <query>" / "google <query>"
    m_search = re.match(r"^(?:search(?:\s+for)?|google)\s+(.+)$", raw, flags=re.IGNORECASE)
    if m_search:
        q = m_search.group(1).strip()
        return [
            ActionStep(action=ActionType.HOTKEY, keys=["ctrl", "l"], wait_ms=120),
            ActionStep(action=ActionType.TYPE_TEXT, text=q, wait_ms=100),
            ActionStep(action=ActionType.HOTKEY, keys=["enter"], wait_ms=150),
        ]

    # "scroll down/up"
    if re.match(r"^scroll\s+(down|up)(?:\s+(\d+))?$", low):
        m_sc = re.match(r"^scroll\s+(down|up)(?:\s+(\d+))?$", low)
        assert m_sc is not None
        direction = -1 if m_sc.group(1) == "down" else 1
        amt = int(m_sc.group(2) or 5) * direction
        cx, cy = (640, 400)
        if snapshot is not None:
            cx, cy = snapshot.window.rect.center
        return [ActionStep(action=ActionType.SCROLL, x=cx, y=cy, scroll_delta=amt, wait_ms=60)]

    # "press <key1>+<key2>"
    m_press = re.match(r"^press\s+([a-z0-9 +_-]+)$", low)
    if m_press:
        keys = [k.strip() for k in re.split(r"[+\s]+", m_press.group(1)) if k.strip()]
        if keys:
            return [ActionStep(action=ActionType.HOTKEY, keys=keys, wait_ms=100)]

    # "click <element name>" matching live UIA elements
    m_click = re.match(r"^(?:click|tap|press button)\s+(.+)$", raw, flags=re.IGNORECASE)
    if m_click and snapshot is not None:
        target_name = m_click.group(1).strip().strip('"\'').lower()
        # Exact match first, then substring match
        matched = next((e for e in snapshot.elements if e.name.lower() == target_name), None)
        if matched is None:
            matched = next((e for e in snapshot.elements if target_name in e.name.lower()), None)
        if matched is not None:
            return [
                ActionStep(
                    action=ActionType.CLICK,
                    element_id=matched.id,
                    wait_ms=80,
                    description=f"Click '{matched.name}'",
                )
            ]

    return None


def _plan_with_local_llm(
    command: str,
    snapshot: UISnapshot | None,
    llm: LocalLLMBackend,
) -> list[ActionStep]:
    """Ask local CPU LLM (with JSON mode + clean filtered UI) to emit a compact ActionStep batch."""
    if snapshot is not None and snapshot.elements:
        # Keep only non-chrome interactive elements with exact element_id so small models stay accurate
        filtered = [
            el.to_compact_line()
            for el in snapshot.elements
            if el.name.strip().lower() not in _NOISY_CHROME_NAMES
            and el.role in ("Button", "Link", "Input", "MenuItem", "Tab", "ComboBox", "Checkbox")
        ][:30]
        ui_context = f'WINDOW: "{snapshot.window.title}"\n' + "\n".join(filtered)
    else:
        ui_context = "No window UI tree."

    prompt = (
        "Convert the user's desktop command into a JSON object: "
        '{"steps": [{"action": "click", "element_id": "e1"}], "done": false}. '
        "Allowed actions: click (element_id), type_text (text), hotkey (keys like ['win'] or ['enter']), "
        "scroll (x, y, scroll_delta). Return ONLY valid JSON.\n\n"
        f"{ui_context}\n\n"
        f"Command: {command}\nJSON:"
    )
    try:
        raw = llm.summarize(prompt, max_tokens=220, format_json=True)  # type: ignore[call-arg]
    except TypeError:
        raw = llm.summarize(prompt, max_tokens=220)
    if not raw:
        return []

    items: Any = None
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, dict) and isinstance(parsed.get("steps"), list):
            items = parsed["steps"]
        elif isinstance(parsed, list):
            items = parsed
    except Exception:
        start = raw.find("[")
        end = raw.rfind("]")
        if start != -1 and end > start:
            try:
                items = json.loads(raw[start : end + 1])
            except Exception:
                items = None

    if not isinstance(items, list):
        return []
    steps: list[ActionStep] = []
    for item in items[:8]:
        if isinstance(item, dict) and "action" in item:
            try:
                steps.append(ActionStep(**item))
            except Exception:
                continue
    return steps


_NOISY_CHROME_NAMES: frozenset[str] = frozenset(
    {
        "minimize",
        "maximize",
        "restore",
        "close",
        "close tab",
        "back",
        "forward",
        "refresh",
        "extensions",
        "favorites",
        "tab groups",
        "import favorites",
        "search tabs",
        "personal profile",
        "control your music, videos, and more",
        "add this page to favorites (ctrl+d)",
        "view site information",
    }
)


def _describe_screen_region(cx: int, cy: int, rect_l: int, rect_t: int, rect_w: int, rect_h: int) -> str:
    rx = (cx - rect_l) / max(1, rect_w)
    ry = (cy - rect_t) / max(1, rect_h)
    horiz = "left" if rx < 0.33 else ("right" if rx > 0.67 else "center")
    vert = "top" if ry < 0.28 else ("bottom" if ry > 0.72 else "middle")
    if vert == "middle" and horiz == "left":
        return "left sidebar"
    if vert == "middle" and horiz == "right":
        return "right sidebar"
    if vert == "middle" and horiz == "center":
        return "center"
    return f"{vert}-{horiz}"


def _format_clean_ui_for_teach(question: str, snapshot: UISnapshot | None, max_items: int = 20) -> str:
    """Filter browser chrome, rank relevant UI controls to the top, and replace raw coords
    with plain-English screen regions so tiny local CPU models stay accurate."""
    if snapshot is None or not snapshot.elements:
        return "No visible UI controls detected."

    q_words = {
        w
        for w in re.findall(r"[a-z0-9]+", question.lower())
        if len(w) >= 3 and w not in {"how", "the", "this", "that", "for", "with", "can", "you", "what", "where"}
    }
    # Expand common UI action synonyms so small models see the exact right button first
    synonyms = {
        "make": {"new", "create", "add"},
        "create": {"new", "add", "create"},
        "repository": {"new", "create", "repositories", "repo"},
        "repo": {"new", "create", "repositories", "repository"},
        "save": {"save", "export", "download"},
        "sign": {"sign", "login", "account", "profile"},
    }
    expanded = set(q_words)
    for w in list(q_words):
        expanded.update(synonyms.get(w, ()))

    r = snapshot.window.rect
    scored: list[tuple[int, str]] = []
    for el in snapshot.elements:
        name = (el.name or "").strip()
        if not name or name.lower() in _NOISY_CHROME_NAMES:
            continue
        if el.role not in ("Button", "Link", "MenuItem", "Tab", "Input", "ComboBox", "Checkbox"):
            continue
        low_name = name.lower()
        score = sum(3 for kw in expanded if kw in low_name)
        if el.role in ("Button", "MenuItem"):
            score += 1
        cx, cy = el.bbox.center
        region = _describe_screen_region(cx, cy, r.left, r.top, r.width, r.height)
        scored.append((score, f'- {el.role} "{name[:50]}" ({region})'))

    scored.sort(key=lambda pair: pair[0], reverse=True)
    lines = [f'App/Page: "{snapshot.window.title}"'] + [line for _, line in scored[:max_items]]
    return "\n".join(lines)


class DirectOnScreenAgent:
    """Executes Floating Bar commands directly on screen when no MCP agent is actively polling."""

    def __init__(
        self,
        policy: SecurityPolicyEngine,
        executor: BatchExecutor,
        llm_getter: Callable[[], LocalLLMBackend],
        snapshot_getter: Callable[[], UISnapshot | None],
        skill_cache: LocalSkillCache | None = None,
    ) -> None:
        self.policy = policy
        self.executor = executor
        self._llm_getter = llm_getter
        self._snapshot_getter = snapshot_getter
        self.skill_cache = skill_cache or LocalSkillCache()

    def handle_command(self, command: str) -> tuple[str, BatchResult | None]:
        """Run in ACT mode (100% live on-screen via skill cache / fast-path / local Ollama) or TEACH mode."""
        low = command.strip().lower()

        # 0. Instant "see/read this page/screen" command (works in BOTH ACT and TEACH modes!)
        if re.match(
            r"^(?:see|read|check|inspect|describe|what(?:'s| is) on)\s+(?:this\s+)?(?:page|screen|window|tab)\b",
            low,
        ):
            snap = self._snapshot_getter()
            active_win = snap.window if snap else None
            perm = self.policy.check_perception_allowed(target_window=active_win)
            if not perm.allowed:
                return perm.reason, None
            clean_ui = _format_clean_ui_for_teach(command, snap, max_items=10)
            llm = self._llm_getter()
            if llm.name != "deterministic":
                ans = llm.summarize(
                    "Summarize what app/website is open and the top 3-4 visible actions in 2-3 short lines.\n\n"
                    f"{clean_ui}\n\nSummary:",
                    max_tokens=110,
                )
                if ans:
                    return ans, None
            return clean_ui, None

        # 1. Check saved local skill cache first (0ms, zero UIA needed if pure hotkey/type/coord macro!)
        cached_steps = (
            self.skill_cache.lookup(command) if self.policy.mode == SessionMode.ACT else None
        )
        if cached_steps:
            res, _post = self.executor.run_batch(cached_steps, stop_on_failure=True)
            if res.success:
                return (
                    f"Replayed saved macro ({res.steps_executed} step(s) in {res.total_duration_ms:.0f}ms): {command}",
                    res,
                )
            return f"Saved macro stopped at step {res.steps_executed}: {res.aborted_reason}", res

        # 2. Try zero-UIA fast commands (open/type/search/press) before even calling UIA!
        if self.policy.mode == SessionMode.ACT:
            fast_no_uia = _parse_fast_command(command, None)
            if fast_no_uia:
                res, _post = self.executor.run_batch(fast_no_uia, stop_on_failure=True)
                if res.success:
                    return (
                        f"Done on screen ({res.steps_executed} step(s) in {res.total_duration_ms:.0f}ms via fast-path): {command}",
                        res,
                    )
                return f"Stopped at step {res.steps_executed}/{res.steps_total}: {res.aborted_reason}", res

        snap = self._snapshot_getter()
        active_win = snap.window if snap else None
        perm = self.policy.check_perception_allowed(target_window=active_win)
        if not perm.allowed:
            return perm.reason, None

        if self.policy.mode == SessionMode.TEACH:
            # Auto-scroll through scrollable pages in Teach Mode so local/standalone
            # guidance inspects the entire page (not just the first viewport).
            all_lines: list[str] = []
            seen: set[str] = set()
            if snap is not None:
                for line in _format_clean_ui_for_teach(command, snap, max_items=18).splitlines():
                    if line not in seen:
                        seen.add(line)
                        all_lines.append(line)
                cx, cy = snap.window.rect.center
                scrolls_done = 0
                prev_snap = snap
                for _ in range(4):
                    if self.policy.is_killed or self.policy.is_paused:
                        break
                    s_res, post = self.executor.run_batch(
                        [ActionStep(action=ActionType.SCROLL, x=cx, y=cy, scroll_delta=-6, wait_ms=140)],
                        initial_snapshot=prev_snap,
                        stop_on_failure=True,
                        skip_post_snapshot=False,
                    )
                    if not s_res.success or post is None:
                        break
                    scrolls_done += 1
                    added = 0
                    for line in _format_clean_ui_for_teach(command, post, max_items=18).splitlines():
                        if line not in seen:
                            seen.add(line)
                            all_lines.append(line)
                            added += 1
                    prev_snap = post
                    if added == 0:
                        break
                if scrolls_done > 0 and not self.policy.is_killed and not self.policy.is_paused:
                    self.executor.run_batch(
                        [
                            ActionStep(action=ActionType.SCROLL, x=cx, y=cy, scroll_delta=6, wait_ms=40)
                            for _ in range(scrolls_done)
                        ],
                        initial_snapshot=prev_snap,
                        stop_on_failure=False,
                        skip_post_snapshot=True,
                    )

            clean_ui = "\n".join(all_lines[:42]) if all_lines else _format_clean_ui_for_teach(command, snap, max_items=18)
            llm = self._llm_getter()
            if llm.name != "deterministic":
                ans = llm.summarize(
                    "You are a thorough, clear software & website guide in Teach Mode. Using ONLY "
                    "the real visible sections/buttons/links gathered across the full page below, "
                    "give a detailed, structured numbered walkthrough answering the user. "
                    "Do NOT invent buttons that are not listed.\n\n"
                    f"{clean_ui}\n\n"
                    f"User question: {command}\n"
                    "Detailed numbered walkthrough:",
                    max_tokens=220,
                )
                if ans:
                    return ans, None
            return (
                f"Full-page controls on '{active_win.title if active_win else 'Desktop'}':\n{clean_ui}",
                None,
            )

        # 3. Element-targeted fast-path (e.g. "click Export") using fresh CacheRequest UIA snapshot
        steps = _parse_fast_command(command, snap)
        source = "fast-path"
        if not steps:
            llm = self._llm_getter()
            if llm.name != "deterministic":
                steps = _plan_with_local_llm(command, snap, llm)
                source = llm.name

        if not steps:
            return (
                f"Couldn't map '{command}' locally. Try 'open <app>', 'click <button>', "
                "'type <text>', 'scroll down', or ask your connected AI agent in chat.",
                None,
            )

        res, _post = self.executor.run_batch(steps, initial_snapshot=snap, stop_on_failure=True)
        if res.success:
            return (
                f"Done on screen ({res.steps_executed} step(s) in {res.total_duration_ms:.0f}ms via {source}): {command}",
                res,
            )
        return (
            f"Stopped at step {res.steps_executed}/{res.steps_total}: {res.aborted_reason}",
            res,
        )
